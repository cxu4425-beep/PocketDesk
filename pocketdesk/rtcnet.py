"""讓 aiortc 在行動網路上撐得住：掉封包、頻寬忽大忽小、短暫斷訊。

aiortc 的預設值是給穩定網路用的，在外面用行動網路時會變成「畫面凍結」或「無法操控」：
- 重傳記錄只有 128 個封包 (6 Mbps 約 0.2 秒)，稍慢的重傳要求就補不回來，畫面停到下一個關鍵格。
- 只聽接收端的頻寬估計，不看掉包率；頻寬突然變小時繼續灌封包，塞到完全沒有畫面。
- 一格的封包一次全部送出，關鍵格很容易塞爆行動網路的緩衝。
- 斷訊後，手機端 SCTP 要等退避計時器 (最長 3 秒) 才重送操作。

都是替換 aiortc/aioice 1.15/0.10 的內部函式；install() 逐項套用，某一項對不上版本就略過那一項。
"""
import asyncio
import logging
import time

log = logging.getLogger(__name__)

HISTORY = 2048              # 重傳記錄 (封包數；要能整除 65536)
LOSS_HIGH, LOSS_LOW = 0.10, 0.02     # 掉包率高於/低於多少才降/升 (與 WebRTC 的 GCC 相同)
LOSS_UP = 1.15              # 沒掉包時每秒上限的回升倍率
LOSS_WINDOW = 1.0           # 秒；掉包率至少統計這麼久 (回報間隔短、封包少時單次數字很跳)
KEY_MIN = 1.0               # 秒；補不回來時主動出關鍵格的最短間隔
RTX_SHARE = 0.5             # 重傳最多佔目前位元率的幾成；超過表示網路塞住了，再補只會更塞
RTX_BURST = 48_000          # bytes；短暫掉一串封包時可以一次補這麼多
PACE_FACTOR = 2.5           # 送出速度上限 = 目前位元率的幾倍
PACE_BURST = 16_000         # bytes；一次最多連續送這麼多，超過才需要等
PACE_MAX_WAIT = 0.25        # 秒；一格最多被拖這麼久
SACK_IDLE = 0.35            # 秒；這麼久沒收到手機的資料就主動送 SACK
SACK_EVERY = 0.25
STUN_EXTRA = 0.4            # 秒；第一個 STUN 回應到了之後，再等其他網卡多久

_installed = False


class LossControl:
    """掉包率 → 位元率上限；最後的目標 = min(接收端估計, 這個上限)。"""

    def __init__(self, top: int, floor: int):
        self.top, self.floor = top, floor
        self.cap = float(top)
        self.remb: int | None = None
        self._last: tuple | None = None      # 上一個統計視窗結尾：(時間, 最高序號, 累計掉包)

    def on_report(self, now: float, highest: int, lost: int, current: int) -> bool:
        """接收端回報 (RR)；滿一個視窗才算一次掉包率。回傳上限有沒有重算。"""
        if self._last is None:
            self._last = (now, highest, lost, current)
            return False
        t, h, n, rate = self._last          # rate：這個視窗的封包是用多少位元率送的 (之後可能已經降過了)
        if now - t < LOSS_WINDOW:
            return False
        self._last = (now, highest, lost, current)
        expected = (highest - h) & 0xFFFFFFFF
        if not 0 < expected < 1 << 31:
            return False
        self.on_loss(min(1.0, max(0, lost - n) / expected), rate)
        return True

    def on_loss(self, loss: float, rate: int) -> None:
        if loss > LOSS_HIGH:
            self.cap = max(self.floor, min(self.cap, rate * (1 - 0.5 * loss)))
        elif loss < LOSS_LOW:
            self.cap = min(self.top, self.cap * LOSS_UP)

    def target(self) -> int:
        return int(min(self.cap, self.remb if self.remb is not None else self.cap))


class Pacer:
    """權杖桶：wait_for(n) 回傳送 n bytes 前要等幾秒。"""

    def __init__(self, now: float):
        self.free_at = now

    def wait_for(self, n: int, bitrate: int, now: float) -> float:
        rate = max(1.0, bitrate * PACE_FACTOR / 8)
        self.free_at = max(self.free_at, now - PACE_BURST / rate) + n / rate
        return min(PACE_MAX_WAIT, max(0.0, self.free_at - now))


def _patch_sender() -> None:
    from aiortc import rtcrtpsender as rs
    from aiortc.codecs import h264
    from aiortc.rtp import (RTCP_PSFB_APP, RTCP_RTPFB_NACK, RtcpPsfbPacket, RtcpRrPacket,
                            RtcpRtpfbPacket, RtcpSrPacket, unpack_remb_fci)
    S = rs.RTCRtpSender
    orig_rtcp, orig_run, orig_rtx = S._handle_rtcp_packet, S._run_rtp, S._retransmit
    enc_attr, hist_attr = "_RTCRtpSender__encoder", "_RTCRtpSender__rtp_history"
    rs.RTP_HISTORY_SIZE = HISTORY

    async def handle_rtcp(self, packet):
        await orig_rtcp(self, packet)
        if self.kind != "video":
            return
        enc = getattr(self, enc_attr, None)
        if enc is None or not hasattr(enc, "target_bitrate"):
            return
        now = time.monotonic()
        if isinstance(packet, RtcpRtpfbPacket) and packet.fmt == RTCP_RTPFB_NACK:
            gone, self._pd_gone = getattr(self, "_pd_gone", False), False
            if gone and now - getattr(self, "_pd_key_at", 0.0) >= KEY_MIN:
                self._pd_key_at = now
                self._send_keyframe()         # 已經補不回來：直接給新的完整畫面
            return
        ctl = getattr(self, "_pd_loss", None)
        if ctl is None:
            ctl = self._pd_loss = LossControl(h264.MAX_BITRATE, h264.MIN_BITRATE)
        ctl.top = h264.MAX_BITRATE            # 使用者可能換了畫質
        if isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_APP:
            try:
                bitrate, ssrcs = unpack_remb_fci(packet.fci)
            except ValueError:
                return
            if self._ssrc not in ssrcs:
                return
            ctl.remb = bitrate
        elif isinstance(packet, (RtcpRrPacket, RtcpSrPacket)):
            mine = [r for r in packet.reports if r.ssrc == self._ssrc]
            if not mine:
                return
            r = mine[-1]
            if not ctl.on_report(now, r.highest_sequence, r.packets_lost, enc.target_bitrate):
                return
            if ctl.remb is None and ctl.cap >= ctl.top:
                return                        # 還沒有估計值也沒掉包：維持起始位元率
        else:
            return
        enc.target_bitrate = ctl.target()

    async def retransmit(self, seq):
        if self.kind == "video":
            p = getattr(self, hist_attr).get(seq % HISTORY)
            if p is None or p.sequence_number != seq:
                self._pd_gone = True          # 太舊，已經不在記錄裡
                return
            br = getattr(getattr(self, enc_attr, None), "target_bitrate", 0)
            if br:
                now, rate = time.monotonic(), br * RTX_SHARE / 8
                t, left = getattr(self, "_pd_rtx", (now, RTX_BURST))
                left = min(RTX_BURST, left + (now - t) * rate) - len(p.payload)
                if left < 0:
                    self._pd_gone = True
                    return
                self._pd_rtx = (now, left)
        await orig_rtx(self, seq)

    async def run_rtp(self, codec):
        if self.kind == "video":
            self._RTCRtpSender__transport = _PacedTransport(self, self.transport, enc_attr)
        await orig_run(self, codec)

    S._handle_rtcp_packet = handle_rtcp
    S._run_rtp = run_rtp
    S._retransmit = retransmit


class _PacedTransport:
    """包在 RTCDtlsTransport 外面，只給視訊 sender 用：影格封包按速度送，重傳與 RTCP 不等。"""

    def __init__(self, sender, inner, enc_attr):
        self._pd = (sender, inner, enc_attr, Pacer(time.monotonic()), sender._ssrc.to_bytes(4, "big"))

    def __getattr__(self, name):
        return getattr(self._pd[1], name)

    async def _send_rtp(self, data: bytes) -> None:
        sender, inner, enc_attr, pacer, ssrc = self._pd
        if data[8:12] == ssrc and not 192 <= data[1] <= 223:       # 影格 (不是 RTX / RTCP)
            br = getattr(getattr(sender, enc_attr, None), "target_bitrate", 0)
            if br:
                wait = pacer.wait_for(len(data), br, time.monotonic())
                if wait > 0.004:              # Windows 計時器約 15 ms，太短的等待沒有意義
                    await asyncio.sleep(wait)
        await inner._send_rtp(data)


def _patch_sctp() -> None:
    """斷訊恢復後，主動送 SACK 讓手機立刻重送操作，不必等它的退避計時器。"""
    from aiortc import rtcsctptransport as st
    T = st.RTCSctpTransport
    orig_state, orig_handle = T._set_state, T._handle_data
    T._send_sack  # noqa: B018  (不存在就整項略過)
    st.SCTP_RTO_MIN, st.SCTP_RTO_MAX = 0.4, 3.0

    async def nudge(self):
        while self._association_state == self.State.ESTABLISHED:
            await asyncio.sleep(SACK_EVERY)
            if time.monotonic() - self._pd_rx < SACK_IDLE:
                continue
            try:
                await self._send_sack()
            except ConnectionError:
                return
            except Exception:
                log.debug("主動 SACK 失敗", exc_info=True)
                return

    async def handle_data(self, data):
        self._pd_rx = time.monotonic()
        await orig_handle(self, data)

    def set_state(self, state):
        before = self._association_state
        orig_state(self, state)
        if state == self.State.ESTABLISHED and before != state:
            self._pd_rx = time.monotonic()
            self._pd_nudge = asyncio.ensure_future(nudge(self))

    T._handle_data, T._set_state = handle_data, set_state


def _patch_stun() -> None:
    """虛擬網卡 (VPN、Hyper-V) 的 STUN 永遠沒有回應，每次連線都白等到逾時。
    有一張網卡拿到外網位址後，其他的最多再等 STUN_EXTRA 秒；TURN 照原本的時間等。"""
    from aioice import ice
    orig = ice.server_reflexive_candidate

    async def reflexive(protocol, stun_server):
        conn = protocol.receiver
        ev = getattr(conn, "_pd_stun", None)
        if ev is None:
            ev = conn._pd_stun = asyncio.Event()
        task = asyncio.ensure_future(orig(protocol, stun_server))
        other = asyncio.ensure_future(ev.wait())
        try:
            await asyncio.wait({task, other}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                await asyncio.wait({task}, timeout=STUN_EXTRA)
            if not task.done():
                raise TimeoutError("STUN")
            res = task.result()
            ev.set()
            return res
        finally:
            other.cancel()
            if not task.done():
                task.cancel()

    ice.server_reflexive_candidate = reflexive


def install() -> None:
    """主機啟動時呼叫；只套用一次。"""
    global _installed
    if _installed:
        return
    _installed = True
    for fn in (_patch_sender, _patch_sctp, _patch_stun):
        try:
            fn()
        except Exception:
            log.warning("網路調校 %s 無法套用 (aiortc 版本不同？)", fn.__name__, exc_info=True)
