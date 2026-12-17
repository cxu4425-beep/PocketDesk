"""WebRTC 效能量測：假擷取來源 (2560x1440，每格都在動) → 真正的 FrameGrabber (節奏/縮放/游標流程)
→ ScreenTrack + 真實編碼器 (webrtc.answer) → 同一行程內的 aiortc 客戶端。
量每個畫質收到的 fps、其中「不同畫面」的 fps (重複影格不算)、解析度、位元率。

用法：python tools/bench_webrtc.py [--seconds 10] [--presets smooth,balanced,sharp]
      PD_ENCODER=libx264 python tools/bench_webrtc.py     (強制軟體編碼)
驗收：流暢 (balanced) >= 57fps @1280x720、清晰 (sharp) >= 29fps @1920x1080 (收到的 fps 與
不同畫面的 fps 都要達標)，否則結束代碼 1。
不連網 (不用 STUN)、不擷取真實螢幕、不讀游標、不碰使用者的 PocketDesk。
CPU % 是整個行程 (含同行程客戶端的軟體解碼)，不等於主機實際負載。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from aiortc import (RTCConfiguration, RTCPeerConnection, RTCRtpSender,  # noqa: E402
                    RTCSessionDescription)

from pocketdesk import capture, config, webrtc  # noqa: E402

SRC_W, SRC_H = 2560, 1440
CRITERIA = {"balanced": (57.0, (1280, 720)), "sharp": (29.0, (1920, 1080))}


def _pattern() -> np.ndarray:
    """寬兩倍的「桌面」：漸層 + 格線 + 文字列，水平捲動時每格都不同。"""
    w = SRC_W * 2
    yy, xx = np.mgrid[0:SRC_H, 0:w]
    img = np.dstack([(xx // 3) % 256, (yy // 3) % 256, ((xx + yy) // 5) % 256]).astype(np.uint8)
    img[::40, :] = 255
    img[:, ::40] = 255
    rng = np.random.default_rng(1)
    for y in range(60, SRC_H, 48):
        x = int(rng.integers(0, 200))
        while x < w - 400:
            cv2.putText(img, "PocketDesk benchmark text 0123456789", (x, y),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
            x += 700
    return img


FAKE_MON = {"index": 1, "left": 0, "top": 0, "width": SRC_W, "height": SRC_H, "primary": True,
            "name": "bench"}


class FakeSource:
    """取代 dxcam/mss 擷取來源：每次 grab 都回傳水平捲動過的新畫面 (複製一份，跟真的一樣花記憶體頻寬)。"""
    name = "fake"

    def __init__(self, base: np.ndarray):
        self.base = base
        self.k = 0

    def grab(self, force: bool):
        off = (self.k * 17) % SRC_W
        self.k += 1
        return np.ascontiguousarray(self.base[:, off:off + SRC_W])

    def close(self):
        pass


def patch_capture(base: np.ndarray) -> None:
    """讓真正的 FrameGrabber 用假來源，不碰真實螢幕/游標。"""
    capture._open_source = lambda mon: FakeSource(base)
    capture._resolve = lambda index: dict(FAKE_MON)
    capture._cursor = lambda: None


class FrameCounter:
    """包住 webrtc._to_i420 記錄送出的 frame_id，算出「不同畫面」的速率。"""

    def __init__(self):
        self.fids: list[int] = []
        self.on = False
        orig = webrtc._to_i420

        async def wrapped(grabber, fid, img):
            if self.on:
                self.fids.append(fid)
            return await orig(grabber, fid, img)
        webrtc._to_i420 = wrapped

    def reset(self):
        self.fids = []


class EncStats:
    """包住 FastH264Encoder.encode 量位元數與編碼時間。"""

    def __init__(self):
        self.bytes = 0
        self.frames = 0
        self.enc_s = 0.0
        self.max_pkts = 0
        self.lock = threading.Lock()
        self.on = False
        orig = webrtc.FastH264Encoder.encode

        def encode(enc, frame, force_keyframe=False):
            t = time.perf_counter()
            payloads, ts = orig(enc, frame, force_keyframe)
            if self.on:
                with self.lock:
                    self.enc_s += time.perf_counter() - t
                    self.frames += 1
                    self.bytes += sum(len(p) for p in payloads)
                    self.max_pkts = max(self.max_pkts, len(payloads))
            return payloads, ts
        webrtc.FastH264Encoder.encode = encode

    def reset(self):
        with self.lock:
            self.bytes, self.frames, self.enc_s, self.max_pkts = 0, 0, 0.0, 0


async def run_preset(key: str, seconds: float, warmup: float, stats: EncStats,
                     counter: FrameCounter) -> dict:
    preset = config.QUALITY_PRESETS[key]
    webrtc.apply_quality(preset)
    g = capture.FrameGrabber(monitor=1, fps=preset["fps"], max_width=preset["max_width"],
                             max_height=preset["max_height"])
    g.start()
    track = webrtc.ScreenTrack(g, lambda: 0)          # 0 = 跟隨畫質
    client = RTCPeerConnection(RTCConfiguration(iceServers=[]))   # 空清單 = 不用 STUN (None 會用 Google 的)
    tr = client.addTransceiver("video", direction="recvonly")
    caps = RTCRtpSender.getCapabilities("video").codecs
    tr.setCodecPreferences([c for c in caps if c.mimeType == "video/H264"]
                           + [c for c in caps if c.mimeType != "video/H264"])
    got = {"times": [], "sizes": []}
    done = asyncio.Event()

    @client.on("track")
    def on_track(t):
        async def consume():
            try:
                while True:
                    f = await t.recv()
                    got["times"].append(time.perf_counter())
                    got["sizes"].append((f.width, f.height))
            except Exception:
                done.set()
        asyncio.ensure_future(consume())

    pc = None
    try:
        async def negotiate():
            await client.setLocalDescription(await client.createOffer())
            return await webrtc.answer({"sdp": client.localDescription.sdp, "type": "offer"}, track, [])
        try:
            pc, ans = await asyncio.wait_for(negotiate(), 20)
        except asyncio.TimeoutError:
            raise RuntimeError("交握逾時 (收集 ICE 候選位址太久)") from None
        await client.setRemoteDescription(RTCSessionDescription(**ans))
        t_end = time.perf_counter() + 15
        while not got["times"] and time.perf_counter() < t_end:
            await asyncio.sleep(0.05)
        if not got["times"]:
            raise RuntimeError(f"15 秒內沒有收到任何畫面 (ICE {client.iceConnectionState} / "
                               f"{pc.iceConnectionState}，連線 {client.connectionState})")
        await asyncio.sleep(warmup)
        stats.reset()
        counter.reset()
        counter.on = True
        stats.on = True
        cpu0, t0 = time.process_time(), time.perf_counter()
        n0 = len(got["times"])
        await asyncio.sleep(seconds)
        t1 = time.perf_counter()
        n1 = len(got["times"])
        cpu = (time.process_time() - cpu0) / (t1 - t0)
        stats.on = False
        counter.on = False
        distinct = len(set(counter.fids)) / (t1 - t0)
        sizes = got["sizes"][n0:n1]
        ts = got["times"][n0:n1]
        gaps = np.diff(ts) * 1000 if len(ts) > 2 else np.array([0.0])
        res = max(set(sizes), key=sizes.count) if sizes else (0, 0)
        with stats.lock:
            mbps = stats.bytes * 8 / (t1 - t0) / 1e6
            enc_ms = stats.enc_s / max(stats.frames, 1) * 1000
            sent_fps = stats.frames / (t1 - t0)
            max_pkts = stats.max_pkts
        return {"preset": key, "label": preset["label"], "fps": (n1 - n0) / (t1 - t0), "res": res,
                "distinct_fps": distinct,
                "sent_fps": sent_fps, "max_pkts": max_pkts,
                "mbps": mbps, "enc_ms": enc_ms, "gap_p99": float(np.percentile(gaps, 99)),
                "gap_max": float(gaps.max()), "cpu": cpu,
                "encoder": webrtc.encoder_name()}
    finally:
        track.stop()
        g.stop()
        g.join(3)
        for p in (pc, client):
            if p is not None:
                try:
                    await asyncio.wait_for(p.close(), 5)
                except Exception:
                    pass


async def main_async(args) -> int:
    webrtc.tune_ice()                     # 每張網卡收集候選位址不要等 aioice 預設的 5 秒
    patch_capture(_pattern())
    name = webrtc.install_encoder()
    print(f"編碼器：{name}  (PD_ENCODER={os.environ.get('PD_ENCODER', '') or '未設定'})")
    stats = EncStats()
    counter = FrameCounter()
    results = []
    for key in args.presets.split(","):
        r = await run_preset(key.strip(), args.seconds, args.warmup, stats, counter)
        results.append(r)
        print(f"  {r['preset']:<9}({r['label']}) {r['res'][0]}x{r['res'][1]}  "
              f"{r['fps']:5.1f} fps (不同畫面 {r['distinct_fps']:.1f}, 送出 {r['sent_fps']:.1f}, "
              f"單格最多 {r['max_pkts']} 封包)  {r['mbps']:5.2f} Mbps  編碼 {r['enc_ms']:.2f} ms/格  "
              f"間隔 p99 {r['gap_p99']:.0f} ms / 最大 {r['gap_max']:.0f} ms  "
              f"CPU {r['cpu'] * 100:.0f}% (含客戶端解碼)  [{r['encoder']}]", flush=True)
    ok = True
    for r in results:
        crit = CRITERIA.get(r["preset"])
        if crit and (min(r["fps"], r["distinct_fps"]) < crit[0] or tuple(r["res"]) != crit[1]):
            print(f"未達標：{r['preset']} 需要 >={crit[0]}fps (不同畫面) @{crit[1][0]}x{crit[1][1]}")
            ok = False
    print("結果：" + ("通過" if ok else "未通過"))
    return 0 if ok else 1


def main() -> int:
    try:     # Windows 主控台 (cp950) 印不出的字元用 ? 代替，不要讓量測中途當掉
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--warmup", type=float, default=2.0)
    ap.add_argument("--presets", default="smooth,balanced,sharp")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
