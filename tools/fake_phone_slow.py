"""電腦看手機延遲量測 (v2.3)：假手機 → 限速路徑 → 真正的 server.py /api/phone/ws + PhoneRelay → 觀看端。

假手機：PyAV libx264 即時編碼 60~120fps (每格都在動)，照 v2.3 手機端 (ShareService) 的送出規則：
  送出佇列 3 格；佇列滿 → 新來的是關鍵影格就清掉舊的從它開始；佇列中間有關鍵影格就丟它之前的騰出空間；
  關鍵影格在最前面就丟新來的、等它送完再要；都不是才 dropAll (整個佇列清掉、之後只收關鍵影格，
  沒有在等的關鍵影格或丟掉的就是關鍵影格才立刻要求)；佇列頭的非關鍵影格超過 150ms → 佇列裡有關鍵影格就跳到它，
  沒有就 dropAll；等關鍵影格時來的非關鍵影格丟掉並要求 (還沒要過：每 0.25 秒最多一次；已要過：每秒補一次)；
  AIMD 照 ShareService.adapt：每秒結算，丟過格、送出卡住 >80% 或畫面等 >100ms → ×0.75；順暢 3 秒 ×1.1 (接近上次上限要 8 秒)；1.5–12Mbps；
  收到主機的 {"t":"key"} 也改送關鍵影格；socket SO_SNDBUF 64KB
  (App 設 32KB，Android/Linux 會加倍成約 64KB；Windows 不加倍，所以這裡直接用 64KB)。
限速：本機 TCP 代理以固定速率轉送 (小接收緩衝，模擬慢網路)，可限手機上傳或觀看端下載。
觀看端：aiohttp WebSocket 客戶端 + PyAV 解碼；延遲 = 收到時間 - pts (同一行程，同一個時鐘)。
事件迴圈：主機 (server.py + PhoneRelay) 跑在預設迴圈 (Windows 上是 Proactor，與 host.py 正式執行相同)；
假手機、觀看端、限速代理另開執行緒跑 Selector 迴圈 (Proactor 的重疊 I/O 會繞過 SO_SNDBUF，手機端背壓才像 Android)。

情境 (預設三個都跑)：
  uplink   手機上傳限速 (預設 3 Mbps，編碼起始 8 Mbps，超過頻寬)：主機端延遲不可累積。
  viewer   觀看端下載限速 (預設 6 Mbps)：合成情境，觀看頁只接受本機連線，實際上不會有慢的下載；
           只用來驗證轉送佇列 5 格 + 積壓丟格要關鍵影格的程式路徑 (relay.dropped > 0)。
  decoder  不限速，觀看端模擬 phone.html 的 WebCodecs 路徑：解碼器設定要 --config-ms、解碼速度 --decode-fps、
           每 3 秒卡 0.3 秒；照 phone.html 的 DECODE_QUEUE_MAX=3 / primed / 要求關鍵影格限流規則
           (電腦上真正的瓶頸是瀏覽器解碼器)。手機固定 30fps (App 的 KEY_MAX_FPS_TO_ENCODER)。
驗收 (未達標結束代碼 1)：調適期後延遲 p95 < 0.5 秒、最後 2 秒最大延遲 < 0.5 秒、解出 >= 10fps
  (decoder 情境的延遲以「解碼完成顯示」的時間算，且積壓重設要發生過)。

用法：python tools/fake_phone_slow.py [--fps 120] [--seconds 15] [--size 960x540]
        [--scenarios uplink,viewer,decoder] [--uplink-kbps 3000] [--viewer-kbps 6000] [--bitrate 6000]
        [--sndbuf-kb 128] [--queue-max 5]   (改 45 可看舊版轉送佇列的行為)
        [--decode-fps 45] [--config-ms 150]
不連網、不擷取螢幕、不注入輸入；設定資料夾用暫存的 POCKETDESK_HOME，埠從 18000 起 (不碰使用者的 PocketDesk)。
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import fractions
import json
import os
import queue
import socket
import statistics
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["POCKETDESK_HOME"] = tempfile.mkdtemp(prefix="pd_fake_phone_")   # 不碰 %APPDATA%\PocketDesk

import aiohttp  # noqa: E402
import av  # noqa: E402
import numpy as np  # noqa: E402
from aiohttp import web  # noqa: E402

from pocketdesk import config, server as srv  # noqa: E402
from pocketdesk.phone_relay import QUEUE_MAX, PhoneRelay  # noqa: E402

KEY = "fake-phone-key-0123456789abcdefghijklmnopqrstu"
BASE_PORT = 18000
LATENCY_LIMIT = 0.5          # 秒
ADAPT_SECONDS = 5.0          # 前段調適期 (手機 AIMD 降速、清掉起步積壓) 不計入驗收
MIN_FPS = 10.0
SEND_QUEUE = 3               # 手機送出佇列 (v2.3)
STALE = 0.150                # 秒；佇列中超過這麼久的畫面丟掉
SNDBUF = 64 * 1024            # = App 設 32KB 經 Linux 加倍後的實際大小
MIN_BITRATE = 1_500_000      # = ShareService.MIN_BITRATE
MAX_BITRATE = 12_000_000     # = ShareService.MAX_BITRATE
KEY_GAP = 0.25               # 秒；手機等關鍵影格、還沒要過時自己要求的最短間隔 (ShareService.KEY_GAP_MS)
KEY_RETRY = 1.0              # 秒；已經要過、還沒來時補要的間隔
WINDOW = 1.0                 # 秒；每秒結算一次 (ShareService.WINDOW_MS)
BUSY_CUT = 0.8               # 一秒內送出卡住超過這麼久 (或丟過格) → 降速 (BUSY_CUT_MS)
BUSY_OK = 0.5                # 一秒內送出不到這麼久 → 有餘裕 (BUSY_OK_MS)
CLEAN_WINDOWS = 3            # 連續幾秒有餘裕才升速
CLEAN_NEAR_CUT = 8           # 已經接近上次降速時的位元率：要更久才再試 (避免來回震盪)
AGE_CUT = 0.100              # 一秒內有畫面在佇列等超過這麼久才送出 → 降速 (AGE_CUT_MS)
AGE_OK = 0.050               # 一秒內最久等待低於這個才算有餘裕 (AGE_OK_MS)
DECODE_QUEUE_MAX = 3         # = phone.html
SETTLE = 1.0                 # = phone.html SETTLE_MS
DECODER_FPS_IN = 30          # decoder 情境：手機編碼上限 (App 的 KEY_MAX_FPS_TO_ENCODER)
STALL_EVERY = 3.0            # decoder 情境：解碼器每隔幾秒卡一下 (GPU 忙)，驗證積壓重設路徑
STALL = 0.3
CHUNK = 4096                 # 限速代理每次轉送的大小
PROXY_BUF = 8 * 1024         # 限速代理的 socket 緩衝 (越小，延遲越不會藏在測試工具裡)


def t_us() -> int:
    return int(time.perf_counter() * 1e6)


async def wait_sent(ws) -> None:
    """等 aiohttp 使用者空間的寫入緩衝清空 (資料都交給核心)。"""
    tr = getattr(getattr(ws, "_writer", None), "transport", None)
    while tr is not None and not ws.closed and tr.get_write_buffer_size() > 0:
        await asyncio.sleep(0.002)


# ================================================================ 限速 TCP 代理

class Throttle:
    """127.0.0.1:port → 127.0.0.1:target；client→target 方向 (up) 或 target→client 方向 (down) 以 kbps 限速。"""

    def __init__(self, port: int, target: int, *, up_kbps: int = 0, down_kbps: int = 0):
        self.port, self.target = port, target
        self.up = up_kbps * 1000 / 8
        self.down = down_kbps * 1000 / 8
        self.server = None

    async def start(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, PROXY_BUF)   # 小緩衝：延遲不藏在代理裡
        s.bind(("127.0.0.1", self.port))
        s.listen(16)
        s.setblocking(False)
        self.server = await asyncio.start_server(self._client, sock=s)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _client(self, cr, cw):
        us = socket.socket()
        us.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, PROXY_BUF)
        us.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, PROXY_BUF)
        us.setblocking(False)
        try:
            await asyncio.get_running_loop().sock_connect(us, ("127.0.0.1", self.target))
        except OSError:
            us.close()
            cw.close()
            return
        sr, sw = await asyncio.open_connection(sock=us)
        await asyncio.gather(self._pipe(cr, sw, self.up), self._pipe(sr, cw, self.down),
                             return_exceptions=True)

    @staticmethod
    async def _pipe(r, w, rate):
        nxt = time.perf_counter()
        try:
            while True:
                data = await r.read(CHUNK)
                if not data:
                    break
                if rate:
                    nxt = max(nxt, time.perf_counter()) + len(data) / rate
                    await asyncio.sleep(max(0.0, nxt - time.perf_counter()))
                w.write(data)
                await w.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass


# ================================================================ 假手機 (編碼執行緒 + 送出)

class Encoder(threading.Thread):
    """依 fps 產生會動的畫面並以 libx264 編碼；輸出 (key, pts_us, data) 交給事件迴圈。"""

    def __init__(self, loop, out, w, h, fps, bitrate):
        super().__init__(daemon=True)
        self.loop, self.out = loop, out
        self.w, self.h, self.fps = w, h, fps
        self.bitrate = bitrate
        self.want_bitrate = bitrate
        self.force_key = threading.Event()
        self.stop = threading.Event()
        self.frames = 0
        self.size = {True: [0, 0], False: [0, 0]}      # 關鍵 / 非關鍵影格：[格數, 位元組]
        rng = np.random.default_rng(1)
        # 像手機畫面的背景：一列列「文字方塊」(低解析度亂數放大) + 少量雜訊，捲動中；關鍵影格大小才像真的
        blocks = rng.integers(0, 2, (h * 2 // 8, w // 8), dtype=np.uint8) * np.uint8(150)
        blocks[::3] = 0                                                      # 行距
        self.bg = (np.kron(blocks, np.ones((8, 8), dtype=np.uint8)) + np.uint8(40)
                   + rng.integers(0, 6, (h * 2, w), dtype=np.uint8))

    def _open(self):
        c = av.CodecContext.create("libx264", "w")
        c.width, c.height, c.pix_fmt = self.w, self.h, "yuv420p"
        c.bit_rate = int(self.bitrate)
        c.framerate = fractions.Fraction(self.fps, 1)
        c.time_base = fractions.Fraction(1, 1_000_000)
        c.gop_size = self.fps * 10            # v2.3：10 秒一個關鍵影格，其餘靠要求
        c.max_b_frames = 0
        c.options = {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline",
                     "maxrate": str(int(self.bitrate)), "bufsize": str(int(self.bitrate // 4))}
        c.open()
        return c

    def _image(self, i):
        h, w = self.h, self.w
        oy = (i * 3) % h
        y = self.bg[oy:oy + h].copy()                                        # 捲動
        bx, by = (i * 11) % (w - 120), (i * 5) % (h - 120)
        y[by:by + 120, bx:bx + 120] = 235
        uv = np.full((h // 2, w), 128, dtype=np.uint8)
        return np.vstack([y, uv])

    def run(self):
        c = self._open()
        period = 1.0 / self.fps
        nxt = time.perf_counter()
        i = 0
        while not self.stop.is_set():
            nxt += period
            if self.want_bitrate != self.bitrate:
                # libx264 開了之後改不了位元率上限：重開 (下一格就是關鍵影格)
                self.bitrate = self.want_bitrate
                c = self._open()
                self.force_key.set()
            pts = t_us()
            f = av.VideoFrame.from_ndarray(self._image(i), format="yuv420p")
            f.pts = pts
            f.time_base = fractions.Fraction(1, 1_000_000)
            key = self.force_key.is_set()
            if key:
                self.force_key.clear()
            f.pict_type = av.video.frame.PictureType.I if key else av.video.frame.PictureType.NONE
            pkts = c.encode(f)
            data = b"".join(bytes(p) for p in pkts)
            if data:
                is_key = any(p.is_keyframe for p in pkts)
                self.frames += 1
                self.size[is_key][0] += 1
                self.size[is_key][1] += len(data)
                self.loop.call_soon_threadsafe(self.out, is_key, pts, data)
            i += 1
            delay = nxt - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                nxt = time.perf_counter()     # 編碼跟不上就不追 (與手機一樣：畫面沒變/來不及就少一格)


class FakePhone:
    """v2.3 手機送出規則 (照 ShareService.enqueue / dropAll / sendLoop)：佇列 3 格、丟 >150ms 舊畫面、
    丟格後要關鍵影格、AIMD 調位元率。"""

    def __init__(self, url, w, h, fps, bitrate, sndbuf=SNDBUF):
        self.url = url
        self.sndbuf = sndbuf
        self.w, self.h, self.fps = w, h, fps
        self.start_bitrate = bitrate
        self.q: collections.deque = collections.deque()
        self.ev = asyncio.Event()
        self.dropped = 0
        self.sent = 0
        self.key_requests = 0
        self.min_bitrate_seen = bitrate
        self.enc = None
        self._win_start = time.perf_counter()
        self._busy = 0.0
        self._clean = 0
        self._max_age = 0.0
        self._cut_at = 0          # 上次降速前的位元率 (網路大概的上限)
        self._drop_flag = False
        self._last_key_req = -1e9
        self.wait_key = True       # = waitKey：丟過格 / 剛連上，只收關鍵影格進佇列
        self.key_pending = False   # = keyPending：已要求、還沒送出的關鍵影格

    def _request_key(self, gap):
        now = time.perf_counter()
        if now - self._last_key_req < gap:
            return False
        self._last_key_req = now
        self.enc.force_key.set()
        return True

    def _drop_all(self):
        """= ShareService.dropAll：整個佇列清掉，從下一個關鍵影格重來；丟到的是關鍵影格就重新要求。"""
        had_key = any(k for k, _, _ in self.q)
        self.dropped += len(self.q)
        self.q.clear()
        self.wait_key = True
        if not self.key_pending or had_key:
            self.key_pending = True
            self._request_key(0)
        self._congested()

    def _drop_stale(self):
        """= ShareService.dropStale：佇列裡有關鍵影格就只丟它之前的，沒有才 dropAll。"""
        if not any(k for k, _, _ in self.q):
            return self._drop_all()
        while self.q and not self.q[0][0]:
            self.q.popleft()
            self.dropped += 1
        self._congested()

    def _push(self, key, pts, data):
        """= ShareService.enqueue"""
        if self.wait_key and not key:
            self.dropped += 1
            if self._request_key(KEY_RETRY if self.key_pending else KEY_GAP):
                self.key_pending = True
            return
        if len(self.q) >= SEND_QUEUE:          # 網路太慢塞住了
            if key:                            # 關鍵影格：清掉比它舊的，從它開始
                self.dropped += len(self.q)
                self.q.clear()
                self.q.append((key, pts, data))
                self.wait_key = False
                self._congested()
                self.ev.set()
                return
            if any(k for k, _, _ in self.q) and not self.q[0][0]:   # = dropBeforeKey
                while not self.q[0][0]:
                    self.q.popleft()
                    self.dropped += 1
                self._congested()
                self.q.append((key, pts, data))
                self.ev.set()
                return
            if self.q[0][0]:                   # 關鍵影格在最前面：丟新來的，等它送完再要下一格
                self.dropped += 1
                self.wait_key = True
                self._congested()
                return
            self.dropped += 1                  # 這一格也丟
            self._drop_all()
            return
        self.q.append((key, pts, data))
        if key:
            self.wait_key = False
        self.ev.set()

    def _congested(self):
        """丟過格：= ShareService 的 dropped = true，下次結算時降速"""
        self._drop_flag = True

    def _adapt(self, took, age=0.0):
        """= ShareService.adapt：依送出佔了多少時間判斷 (不看單格耗時)"""
        self._busy += took
        self._max_age = max(self._max_age, age)
        now = time.perf_counter()
        if now - self._win_start < WINDOW:
            return
        br = self.enc.want_bitrate
        if self._drop_flag or self._busy > BUSY_CUT or self._max_age > AGE_CUT:
            self._cut_at = br
            br = max(MIN_BITRATE, int(br * 0.75))
            self._clean = 0
        elif self._busy < BUSY_OK and self._max_age < AGE_OK:
            self._clean += 1
            near = br * 1.1 >= self._cut_at
            if self._clean >= (CLEAN_NEAR_CUT if near else CLEAN_WINDOWS):
                self._clean = 0
                br = min(MAX_BITRATE, int(br * 1.1))
                if br > self._cut_at:
                    self._cut_at = 0      # 超過上次的上限還很順：網路變好了，恢復正常升速
        else:
            self._clean = 0
        self.enc.want_bitrate = br
        self.min_bitrate_seen = min(self.min_bitrate_seen, br)
        self._drop_flag = False
        self._win_start = now
        self._busy = 0.0
        self._max_age = 0.0

    async def run(self, session: aiohttp.ClientSession, stop: asyncio.Event):
        ws = await session.ws_connect(self.url, max_msg_size=0)
        sock = ws._response.connection.transport.get_extra_info("socket") if ws._response.connection else None
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.sndbuf)
            except OSError:
                pass
        self.compress = ws.compress

        async def reader():
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    if data.get("t") == "key":
                        self.key_requests += 1
                        self.enc.force_key.set()

        rt = asyncio.ensure_future(reader())
        await ws.send_str(json.dumps({"t": "info", "name": "fake", "w": self.w, "h": self.h,
                                      "vw": self.w, "vh": self.h, "control": False}))
        self.enc = Encoder(asyncio.get_running_loop(), self._push, self.w, self.h, self.fps, self.start_bitrate)
        self.enc.start()
        try:
            while not stop.is_set():
                if not self.q:
                    self.ev.clear()
                    try:
                        await asyncio.wait_for(self.ev.wait(), 0.2)
                    except asyncio.TimeoutError:
                        self._adapt(0.0)
                        continue
                    continue
                key, pts, data = self.q.popleft()
                if not key and t_us() - pts > STALE * 1e6:   # 太舊了：丟掉，跳到關鍵影格或立刻要一格
                    self.dropped += 1
                    self._drop_stale()
                    continue
                if key:
                    self.key_pending = False   # 關鍵影格一定送
                age = t_us() / 1e6 - pts / 1e6
                t0 = time.perf_counter()
                await ws.send_bytes(bytes([1 if key else 0]) + struct.pack(">Q", pts) + data)
                await wait_sent(ws)        # 像 Android 的阻塞 write：資料進了核心緩衝才算送出
                self.sent += 1
                self._adapt(time.perf_counter() - t0, age)
        finally:
            self.enc.stop.set()
            rt.cancel()
            await ws.close()


# ================================================================ 觀看端

class Viewer:
    def __init__(self, url):
        self.url = url
        self.samples: list[tuple[float, float]] = []   # (收到時間, 延遲秒)
        self.pts_t: list[tuple[int, float]] = []      # (pts, 收到時間)
        self.decoded: list[float] = []
        self.errors = 0
        self.key_seen = 0

    async def run(self, session: aiohttp.ClientSession, stop: asyncio.Event, ready: asyncio.Event):
        ws = await session.ws_connect(self.url, max_msg_size=0)
        self.compress = ws.compress
        dq: queue.Queue = queue.Queue()
        dt = threading.Thread(target=self._decode, args=(dq,), daemon=True)   # 解碼另開執行緒，不卡事件迴圈
        dt.start()
        ready.set()
        try:
            while not stop.is_set():
                try:
                    msg = await ws.receive(timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if msg.type != aiohttp.WSMsgType.BINARY:
                    if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                now = time.perf_counter()
                buf = msg.data
                key = buf[0] & 1
                pts = struct.unpack(">Q", buf[1:9])[0]
                self.samples.append((now, now - pts / 1e6))
                self.pts_t.append((pts, now))
                if key:
                    self.key_seen += 1
                await self.on_frame(ws, bool(key), pts, buf[9:], dq)
        finally:
            dq.put(None)
            await ws.close()

    async def on_frame(self, ws, key, pts, data, dq):
        dq.put((key, data))

    def _decode(self, dq):
        ctx = av.CodecContext.create("h264", "r")
        got_key = False
        while (item := dq.get()) is not None:
            key, data = item
            got_key = got_key or bool(key)
            if not got_key:
                continue
            try:
                for _ in ctx.decode(av.Packet(data)):
                    self.decoded.append(time.perf_counter())
            except av.FFmpegError:
                self.errors += 1
                got_key = False


class BrowserViewer(Viewer):
    """模擬 phone.html 的 WebCodecs 路徑：解碼器設定要時間 (期間送進去的格子也算在佇列裡)、解碼速度有限、
    偶爾卡住；積壓規則照 phone.html：出過第一格且積壓消化過一次 (settled) 後 decodeQueueSize > 3 → 重設，
    要求關鍵影格限流 0.5 / 1 秒。"""

    def __init__(self, url, decode_fps, config_ms):
        super().__init__(url)
        self.cost = 1.0 / decode_fps
        self.config = config_ms / 1000
        self.lock = threading.Lock()
        self.gen = 0              # 目前解碼器的代數；0 = 沒有解碼器
        self._next_gen = 0
        self.pending = 0          # = decoder.decodeQueueSize
        self.primed = False
        self.primed_at = 0.0
        self.settled = False
        self.resets = 0
        self.key_reqs = 0
        self._last_key = -1e9
        self.shown: list[tuple[float, float]] = []   # (顯示時間, 延遲秒)

    async def _request_key(self, ws, gap):
        now = time.perf_counter()
        if now - self._last_key < gap:
            return
        self._last_key = now
        self.key_reqs += 1
        await ws.send_str(json.dumps({"t": "key"}))

    async def on_frame(self, ws, key, pts, data, dq):
        """= phone.html onFrame"""
        with self.lock:
            gen, primed, pending = self.gen, self.primed, self.pending
        if gen == 0:
            if not key:
                return await self._request_key(ws, 1.0)
            with self.lock:
                self._next_gen += 1
                self.gen = gen = self._next_gen
                self.primed, self.settled, self.pending = False, False, 0
        if primed and not self.settled and (pending <= DECODE_QUEUE_MAX
                                            or time.perf_counter() - self.primed_at > SETTLE):
            self.settled = True
        if self.settled and pending > DECODE_QUEUE_MAX:
            with self.lock:
                self.gen, self.primed, self.settled, self.pending = 0, False, False, 0
            self.resets += 1
            if key:
                return await self.on_frame(ws, key, pts, data, dq)
            return await self._request_key(ws, 0.5)
        with self.lock:
            self.pending += 1
        dq.put((gen, pts, data))

    def _decode(self, dq):
        ctx, cur = None, None
        stall_at = time.perf_counter() + STALL_EVERY
        while (item := dq.get()) is not None:
            gen, pts, data = item
            if gen != self.gen:
                continue                      # 解碼器已重設：close() 會丟掉還沒解的格子
            if gen != cur:
                cur = gen
                ctx = av.CodecContext.create("h264", "r")
                time.sleep(self.config)       # 硬體解碼器設定 (D3D11 / MediaFoundation)
                if gen != self.gen:
                    continue
            t0 = time.perf_counter()
            if t0 >= stall_at:
                time.sleep(STALL)
                stall_at = t0 + STALL_EVERY
                t0 = time.perf_counter()
            try:
                out = list(ctx.decode(av.Packet(data)))
            except av.FFmpegError:
                self.errors += 1
                out = []
            rest = self.cost - (time.perf_counter() - t0)
            if rest > 0:
                time.sleep(rest)
            now = time.perf_counter()
            with self.lock:
                if gen != self.gen:
                    continue
                self.pending -= 1
                if out and not self.primed:
                    self.primed, self.primed_at = True, now
            if out:
                self.decoded.append(now)
                self.shown.append((now, now - pts / 1e6))


# ================================================================ 主程式

def free_port(start: int) -> int:
    for p in range(start, start + 200):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("找不到空埠")


async def scenario(name: str, args) -> bool:
    w, h = (int(x) for x in args.size.lower().split("x"))
    settings = config.Settings(access_key=KEY, allow_control=False, notify_on_connect=False, device_name="fake")
    store = SimpleNamespace(settings=settings, update=lambda **kw: None)
    relay = PhoneRelay(queue_max=args.queue_max)
    arrive: list[tuple[float, float]] = []      # 主機收到影格的延遲 (分辨卡在上傳還是轉送)
    host_t: dict[int, float] = {}               # pts -> 主機收到時間 (算轉送多花的時間)
    orig_relay = relay._relay_frame

    def relay_frame(data):
        now = time.perf_counter()
        pts = struct.unpack(">Q", data[1:9])[0]
        arrive.append((now, now - pts / 1e6))
        host_t[pts] = now
        orig_relay(data)

    relay._relay_frame = relay_frame
    server = srv.Server(store=store, grabber=None, controller=SimpleNamespace(enabled=False, handle=lambda *a, **k: None),
                        relay=relay, get_status=lambda: {})
    lan_r = web.AppRunner(server.remote_app(via="lan"), access_log=None)
    loc_r = web.AppRunner(server.local_app(), access_log=None)
    await lan_r.setup()
    await loc_r.setup()
    lan_p = free_port(BASE_PORT)
    await web.TCPSite(lan_r, "127.0.0.1", lan_p).start()
    loc_p = free_port(lan_p + 1)
    await web.TCPSite(loc_r, "127.0.0.1", loc_p).start()
    up_kbps = args.uplink_kbps if name == "uplink" else 0
    down_kbps = args.viewer_kbps if name == "viewer" else 0
    fps = DECODER_FPS_IN if name == "decoder" else args.fps
    # viewer 情境測的是主機轉送丟格 (手機上傳不限速、AIMD 不介入)：手機位元率要比觀看端頻寬高才會壅塞
    phone_kbps = args.viewer_bitrate if name == "viewer" else args.bitrate
    ports = [free_port(loc_p + 1)]
    ports.append(free_port(ports[0] + 1))
    phone = FakePhone(f"ws://127.0.0.1:{ports[0]}/api/phone/ws?role=phone&key={KEY}", w, h, fps, phone_kbps * 1000,
                      sndbuf=args.sndbuf_kb * 1024)
    vurl = f"ws://127.0.0.1:{ports[1]}/api/phone/ws?role=viewer&key={KEY}"
    viewer = BrowserViewer(vurl, args.decode_fps, args.config_ms) if name == "decoder" else Viewer(vurl)

    async def clients():
        tp = Throttle(ports[0], lan_p, up_kbps=up_kbps)
        await tp.start()
        tv = Throttle(ports[1], loc_p, down_kbps=down_kbps)
        await tv.start()
        stop = asyncio.Event()
        ready = asyncio.Event()
        try:
            async with aiohttp.ClientSession() as session:
                vt = asyncio.ensure_future(viewer.run(session, stop, ready))
                await asyncio.wait_for(ready.wait(), 5)
                pt = asyncio.ensure_future(phone.run(session, stop))
                t0 = time.perf_counter()
                await asyncio.sleep(args.seconds)
                stop.set()
                await asyncio.gather(pt, vt, return_exceptions=True)
        finally:
            await tp.close()
            await tv.close()
        return t0

    # 假手機端需要 Selector 迴圈 (見檔頭)；主機留在這個 (預設) 迴圈，跟正式執行一樣
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    t0 = await asyncio.to_thread(asyncio.run, clients(), loop_factory=factory)
    t_end = time.perf_counter()
    await relay.close_all()
    await lan_r.cleanup()
    await loc_r.cleanup()

    samples = viewer.shown if name == "decoder" else viewer.samples
    steady = [lat for t, lat in samples if t - t0 >= ADAPT_SECONDS]
    tail = [lat for t, lat in samples if t >= t_end - 2.0]
    dfps = sum(1 for t in viewer.decoded if t - t0 >= ADAPT_SECONDS) / max(0.1, args.seconds - ADAPT_SECONDS)
    p50 = statistics.median(steady) if steady else float("inf")
    p95 = sorted(steady)[int(len(steady) * 0.95) - 1] if len(steady) >= 20 else float("inf")
    tmax = max(tail) if tail else float("inf")
    ok = p95 < LATENCY_LIMIT and tmax < LATENCY_LIMIT and dfps >= MIN_FPS
    if name == "viewer":
        ok = ok and relay.dropped > 0
    if name == "decoder":
        ok = ok and viewer.resets > 0
    loop_name = type(asyncio.get_running_loop()).__name__
    print(f"[{name}] 限速 上傳 {up_kbps or '-'} kbps / 觀看 {down_kbps or '-'} kbps · {fps}fps {w}x{h} "
          f"· 轉送佇列 {relay.queue_max} · 主機迴圈 {loop_name}")
    sz = phone.enc.size if phone.enc else {True: [0, 0], False: [0, 0]}
    avg = {k: v[1] // max(1, v[0]) // 1024 for k, v in sz.items()}
    print(f"  手機：編碼 {phone.enc.frames if phone.enc else 0} 格 (關鍵 {sz[True][0]} 格平均 {avg[True]} KB、"
          f"其他平均 {avg[False]} KB)、送出 {phone.sent}、丟 {phone.dropped}、"
          f"主機要求關鍵影格 {phone.key_requests} 次、位元率最低 {phone.min_bitrate_seen // 1000} kbps、"
          f"permessage-deflate {'有' if phone.compress else '無'}")
    host_lat = sorted(lat for t, lat in arrive if t - t0 >= ADAPT_SECONDS)
    hp95 = host_lat[int(len(host_lat) * 0.95) - 1] if len(host_lat) >= 20 else float("nan")
    relay_add = sorted(t - host_t[p] for p, t in viewer.pts_t if p in host_t and t - t0 >= ADAPT_SECONDS)
    rp95 = relay_add[int(len(relay_add) * 0.95) - 1] if len(relay_add) >= 20 else float("nan")
    print(f"  主機：收到 {len(arrive)} 格 (延遲 p95 {hp95 * 1000:.0f} ms)、轉送丟 {relay.dropped} 格、"
          f"主機→觀看端多花 p95 {rp95 * 1000:.0f} ms")
    print(f"  觀看端：收到 {len(viewer.samples)} 格、解出 {dfps:.1f} fps、關鍵影格 {viewer.key_seen}、解碼錯誤 {viewer.errors}、"
          f"permessage-deflate {'有' if viewer.compress else '無'}")
    if name == "decoder":
        print(f"  模擬解碼器：{args.decode_fps} fps、設定 {args.config_ms} ms、每 {STALL_EVERY:.0f} 秒卡 {STALL * 1000:.0f} ms · "
              f"積壓重設 {viewer.resets} 次、觀看端要求關鍵影格 {viewer.key_reqs} 次 (延遲以顯示時間算)")
    print(f"  延遲 (調適期 {ADAPT_SECONDS:.0f} 秒後)：p50 {p50 * 1000:.0f} ms、p95 {p95 * 1000:.0f} ms、"
          f"最後 2 秒最大 {tmax * 1000:.0f} ms → {'通過' if ok else '未達標'}")
    return ok


async def main(args) -> int:
    results = []
    for name in [s.strip() for s in args.scenarios.split(",") if s.strip()]:
        if name not in ("uplink", "viewer", "decoder"):
            raise SystemExit(f"未知情境 {name}")
        results.append(await scenario(name, args))
    return 0 if all(results) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fps", type=int, default=120)
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--size", default="960x540")
    ap.add_argument("--scenarios", default="uplink,viewer,decoder")
    ap.add_argument("--uplink-kbps", type=int, default=3000)
    ap.add_argument("--viewer-kbps", type=int, default=6000)
    ap.add_argument("--bitrate", type=int, default=6000, help="手機編碼起始位元率 kbps (= ShareService.START_BITRATE)")
    ap.add_argument("--viewer-bitrate", type=int, default=8000, help="viewer 情境的手機位元率 kbps (需高於 --viewer-kbps)")
    ap.add_argument("--sndbuf-kb", type=int, default=SNDBUF // 1024, help="假手機 SO_SNDBUF (KB)")
    ap.add_argument("--queue-max", type=int, default=QUEUE_MAX, help="主機轉送佇列 (舊版 45)")
    ap.add_argument("--decode-fps", type=int, default=45, help="decoder 情境：模擬解碼速度")
    ap.add_argument("--config-ms", type=int, default=150, help="decoder 情境：解碼器設定時間")
    # 主機用預設迴圈 (Windows = Proactor，與 host.py 相同)；假手機端在 scenario() 裡另開 Selector 迴圈
    sys.exit(asyncio.run(main(ap.parse_args())))
