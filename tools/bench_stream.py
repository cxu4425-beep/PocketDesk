"""H.264 WebSocket 串流效能量測：假擷取來源 (2560x1440，每格都在動) → 真正的 FrameGrabber → 真正的
/api/stream/ws (server.py，本機 aiohttp，127.0.0.1:18000 起找空埠) → 同一行程內的 aiohttp WebSocket 客戶端
→ PyAV 解碼 (另一條執行緒)。

量測：
  1. 各畫質解出的 fps / 解析度 / 位元率 / 送出延遲 (主機取格時間戳 → 客戶端收到；不含擷取→取格與解碼時間)。
  2. 限速：客戶端以約 3 Mbps 讀取 (小接收緩衝，模擬慢網路)，確認自動降速後延遲不累積 (排隊 < 0.5 秒)。

用法：python tools/bench_stream.py [--seconds 8] [--presets balanced,sharp] [--throttle-mbps 3] [--throttle-seconds 20]
      PD_ENCODER=libx264 python tools/bench_stream.py     (強制軟體編碼)
驗收 (未達標結束代碼 1)：
  流暢 (balanced) 解出 >= 57fps @1280x720、清晰 (sharp) >= 29fps @1920x1080；
  限速：前段調適期之後延遲 p95 < 0.5 秒，且位元率降到起始值的 75% 以下。
不連網、不擷取真實螢幕、不讀游標、不注入輸入 (allow_control=False)、不碰使用者的 PocketDesk
(設定資料夾用暫存的 POCKETDESK_HOME，埠從 18000 起)。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
os.environ["POCKETDESK_HOME"] = tempfile.mkdtemp(prefix="pd_bench_stream_")   # 不碰 %APPDATA%\PocketDesk

import aiohttp  # noqa: E402
import av  # noqa: E402
import numpy as np  # noqa: E402
from aiohttp import web  # noqa: E402

import bench_webrtc  # noqa: E402  (假擷取來源 / 測試畫面)
from pocketdesk import capture, config, h264, server as srv  # noqa: E402

CRITERIA = {"balanced": (57.0, (1280, 720)), "sharp": (29.0, (1920, 1080))}
LATENCY_LIMIT = 0.5          # 秒：限速時調適後的延遲 p95 上限
ADAPT_SECONDS = 6.0          # 限速開始後多久算調適期 (不計入延遲驗收)
BASE_PORT = 18000
KEY = "bench-key-0123456789abcdefghijklmnopqrstuvw"


class NullController:
    """不注入任何輸入。"""
    enabled = False

    def handle(self, ev, owner=None):
        pass

    def release_all(self, owner=None):
        pass


class NullRelay:
    async def close_all(self):
        pass

    async def close_phone(self):
        pass


def free_port(start: int = BASE_PORT) -> int:
    for p in range(start, start + 200):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("找不到空的測試埠 (18000~18199)")


class Decoder(threading.Thread):
    """PyAV 軟體解碼 (另一條執行緒，不拖慢同一個 event loop 上的伺服器)。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.q: queue.Queue = queue.Queue()
        self.ctx = av.CodecContext.create("h264", "r")
        self.times: list[float] = []
        self.sizes: list[tuple[int, int]] = []
        self.errors = 0
        self.lock = threading.Lock()

    def run(self):
        got_key = False
        while True:
            item = self.q.get()
            if item is None:
                return
            key, data = item
            if not got_key:
                if not key:
                    continue          # 關鍵格之前的影格丟掉 (與 client.html 相同)
                got_key = True
            try:
                frames = self.ctx.decode(av.Packet(data))
            except av.FFmpegError:
                self.errors += 1
                continue
            now = time.perf_counter()
            with self.lock:
                for f in frames:
                    self.times.append(now)
                    self.sizes.append((f.width, f.height))

    def recent(self, now: float, span: float = 1.0) -> int:
        """最近 span 秒解出幾格 (與 client.html 一樣回報「顯示」的 fps，不是收到的訊息數)。"""
        with self.lock:
            return sum(1 for t in self.times[-400:] if now - t <= span)

    def window(self, t0: float, t1: float):
        with self.lock:
            idx = [i for i, t in enumerate(self.times) if t0 <= t < t1]
            return len(idx), [self.sizes[i] for i in idx]


async def start_server(preset_key: str, port: int):
    preset = config.QUALITY_PRESETS[preset_key]
    settings = config.Settings(access_key=KEY, quality=preset_key, fps=0, allow_control=False,
                               notify_on_connect=False, device_name="bench")
    store = SimpleNamespace(settings=settings, update=lambda **kw: None)
    g = capture.FrameGrabber(monitor=1, fps=preset["fps"], max_width=preset["max_width"],
                             max_height=preset["max_height"])
    g.start()
    server = srv.Server(store=store, grabber=g, controller=NullController(), relay=NullRelay(),
                        get_status=lambda: {})
    runner = web.AppRunner(server.remote_app(via="lan"), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return server, g, runner


async def stop_server(server, g, runner):
    await server.close()
    await runner.cleanup()
    g.stop()
    g.join(3)


async def run_case(preset_key: str, seconds: float, warmup: float, throttle_bps: float = 0.0) -> dict:
    port = free_port()
    server, g, runner = await start_server(preset_key, port)
    dec = Decoder()
    dec.start()
    sid = "bench-" + os.urandom(6).hex()
    info = {"enc": None, "rates": [], "lat": [], "bytes": [], "keys": 0}
    try:
        async with aiohttp.ClientSession() as http:
            ws = await http.ws_connect(f"http://127.0.0.1:{port}/api/stream/ws?key={KEY}&sid={sid}",
                                       max_msg_size=16 * 1024 * 1024)
            if throttle_bps:
                sock = ws.get_extra_info("socket")
                if sock is not None:     # 小接收緩衝：慢網路時排隊在送出端 (而不是本機核心的大緩衝裡)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            st = None
            t_start = time.perf_counter()
            budget_t = time.perf_counter()        # 限速 token bucket：可以讀下一則的時間

            async def stats_loop():
                while True:
                    await asyncio.sleep(1.0)
                    now = time.perf_counter()
                    fps = dec.recent(now)
                    await ws.send_json({"t": "stats", "q": dec.q.qsize(), "fps": fps})

            stats_task = asyncio.ensure_future(stats_loop())
            end = t_start + warmup + seconds
            try:
                while time.perf_counter() < end:
                    try:
                        msg = await ws.receive(timeout=max(0.05, end - time.perf_counter()))
                    except asyncio.TimeoutError:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        obj = msg.json()
                        if obj.get("t") == "enc":
                            info["enc"] = obj.get("name")
                        elif obj.get("t") == "rate":
                            info["rates"].append((time.perf_counter() - t_start, obj.get("kbps")))
                        continue
                    if msg.type != aiohttp.WSMsgType.BINARY:
                        raise RuntimeError(f"串流中斷：{msg.type} {msg.data!r}")
                    if st is None:
                        st = server.sessions[sid].stream
                    now_m = time.monotonic()
                    now = time.perf_counter()
                    flags, pts = struct.unpack(">BQ", msg.data[:9])
                    data = msg.data[9:]
                    info["keys"] += flags & 1
                    info["lat"].append((now - t_start, now_m - (st.t0 + pts / 1e6)))
                    info["bytes"].append((now - t_start, len(msg.data)))
                    dec.q.put((bool(flags & 1), data))
                    if throttle_bps:
                        budget_t = max(budget_t, now) + len(msg.data) * 8 / throttle_bps
                        wait = budget_t - time.perf_counter()
                        if wait > 0:
                            await asyncio.sleep(wait)
            finally:
                stats_task.cancel()
            await ws.close()
            t0, t1 = t_start + warmup, end
            await asyncio.sleep(0.3)                     # 讓解碼執行緒追上
            n, sizes = dec.window(t0, t1)
            res = max(set(sizes), key=sizes.count) if sizes else (0, 0)
            span = t1 - t0
            mbps = sum(b for t, b in info["bytes"] if t >= warmup) * 8 / span / 1e6
            lat_all = [x for _, x in info["lat"]]
            return {"preset": preset_key, "fps": n / span, "res": res, "mbps": mbps,
                    "enc": info["enc"], "rates": info["rates"], "lat": info["lat"], "bytes": info["bytes"],
                    "lat_p50": float(np.percentile(lat_all, 50)) if lat_all else 0.0,
                    "lat_p95": float(np.percentile(lat_all, 95)) if lat_all else 0.0,
                    "keys": info["keys"], "dec_errors": dec.errors,
                    "skipped": st.skipped if st else 0, "sent": st.frames if st else 0,
                    "final_kbps": (st.bitrate // 1000) if st else 0,
                    "start_kbps": config.QUALITY_PRESETS[preset_key]["bitrate"] // 1000}
    finally:
        dec.q.put(None)
        await stop_server(server, g, runner)


async def main_async(args) -> int:
    bench_webrtc.patch_capture(bench_webrtc._pattern())
    name = h264.select_encoder()
    print(f"編碼器：{name}  (PD_ENCODER={os.environ.get('PD_ENCODER', '') or '未設定'})", flush=True)
    ok = True
    for key in [k.strip() for k in args.presets.split(",") if k.strip()]:
        r = await run_case(key, args.seconds, args.warmup)
        print(f"  {key:<9}{r['res'][0]}x{r['res'][1]}  解出 {r['fps']:5.1f} fps  {r['mbps']:5.2f} Mbps  "
              f"送出延遲 p50 {r['lat_p50'] * 1000:.0f} ms / p95 {r['lat_p95'] * 1000:.0f} ms  "
              f"送出 {r['sent']} 格、跳過 {r['skipped']}、關鍵格 {r['keys']}、解碼錯誤 {r['dec_errors']}  "
              f"[{r['enc']}]", flush=True)
        crit = CRITERIA.get(key)
        if crit and (r["fps"] < crit[0] or tuple(r["res"]) != crit[1]):
            print(f"未達標：{key} 需要 >= {crit[0]} fps @{crit[1][0]}x{crit[1][1]}")
            ok = False
        if r["dec_errors"]:
            print(f"未達標：{key} 有解碼錯誤")
            ok = False
    if args.throttle_mbps > 0:
        bps = args.throttle_mbps * 1e6
        r = await run_case("balanced", args.throttle_seconds, 0.0, throttle_bps=bps)
        late = [x for t, x in r["lat"] if t >= ADAPT_SECONDS]
        p95 = float(np.percentile(late, 95)) if late else float("inf")
        mx = max(late) if late else float("inf")
        peak = max((x for _, x in r["lat"]), default=0.0)
        rates = " → ".join(str(k) for _, k in r["rates"][:14]) + (" …" if len(r["rates"]) > 14 else "")
        print(f"  限速 {args.throttle_mbps:g} Mbps (balanced)：收到 {r['mbps']:.2f} Mbps，解出 {r['fps']:.1f} fps，"
              f"位元率 {r['start_kbps']} → {r['final_kbps']} kbps ({rates})", flush=True)
        print(f"    送出延遲：調適期最高 {peak * 1000:.0f} ms；{ADAPT_SECONDS:g} 秒後 p95 {p95 * 1000:.0f} ms / "
              f"最高 {mx * 1000:.0f} ms；送出 {r['sent']} 格、跳過 {r['skipped']}、關鍵格 {r['keys']}", flush=True)
        if p95 >= LATENCY_LIMIT:
            print(f"未達標：限速時延遲 p95 {p95:.2f} 秒 >= {LATENCY_LIMIT} 秒 (畫面在排隊)")
            ok = False
        if r["final_kbps"] > r["start_kbps"] * 0.75:
            print("未達標：限速時位元率沒有自動降低")
            ok = False
    print("結果：" + ("通過" if ok else "未通過"))
    return 0 if ok else 1


def main() -> int:
    try:     # Windows 主控台 (cp950) 印不出的字元用 ? 代替
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--warmup", type=float, default=2.0)
    ap.add_argument("--presets", default="balanced,sharp")
    ap.add_argument("--throttle-mbps", type=float, default=3.0, help="0 = 不測限速")
    ap.add_argument("--throttle-seconds", type=float, default=20.0)
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
