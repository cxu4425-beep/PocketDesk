"""電腦看手機：手機推 H.264 影格上來，轉給電腦上的觀看頁；觀看頁的控制再轉回手機 (SPEC §5、§7)。
v2.3：轉送佇列 45→5 格；積壓時丟非關鍵影格並要求關鍵影格 (限流)，關鍵影格到了就清掉舊積壓；
每格等寫入緩衝清空才送下一格，積壓只會留在佇列裡 (會丟)，延遲不累積。"""
import asyncio
import json
import logging
import math
import time

from aiohttp import WSMsgType

log = logging.getLogger(__name__)

QUEUE_MAX = 5             # 每個觀看端最多積壓幾張影格 (30fps 約 0.17 秒)，滿了就丟掉等關鍵影格
KEY_GAP = 0.3             # 秒；丟格後要求關鍵影格的最短間隔 (多個觀看端 / 連續丟格只送一次)
KEY_RETRY = 1.0           # 秒；等關鍵影格時，超過這麼久還沒來就再要求一次 (請求可能被手機吃掉)
SEND_POLL = 0.002         # 秒；等觀看端寫入緩衝清空的輪詢間隔
FRAME_HEADER = 9          # flags 1B + pts 8B
AUDIO_FLAG = 2            # v2.4：flags bit1 = 手機的聲音 (Opus / AAC 封包)
AUDIO_QUEUE = 8           # 每個觀看端最多積壓幾個聲音封包 (約 160ms)，滿了丟最舊的
AUDIO_STATES = {"ok", "off", "denied", "unsupported", "error"}
AUDIO_CODECS = {"opus", "aac"}
MAX_ACFG = 64             # AAC AudioSpecificConfig (base64) 長度上限
MAX_PTS = 400             # 手勢最多幾個點
MAX_TEXT = 500
GLOBAL_ACTIONS = {"back", "home", "recents", "notifications"}
KEYPRESS_KEYS = {"Backspace", "Enter"}


def _now() -> float:
    """限流用的時鐘 (測試可替換；不要直接改 time.monotonic，asyncio 也在用)。"""
    return time.monotonic()


def _num(v):
    """有限的數字 (排除 bool / NaN / inf)；不合格回 None。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _int(v, lo=0, hi=100_000):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        return None
    return v


def clean_info(data: dict) -> dict:
    """手機送來的 info 只留白名單欄位並檢查型別。"""
    out = {}
    name = data.get("name")
    if isinstance(name, str):
        out["name"] = name[:64]
    for k in ("w", "h", "vw", "vh"):
        v = _int(data.get(k))
        if v is not None:
            out[k] = v
    if isinstance(data.get("control"), bool):
        out["control"] = data["control"]
    # v2.4 聲音：audio = 手機能不能分享聲音 (ok/off/denied/unsupported/error)；acodec/acfg = 解碼設定
    if data.get("audio") in AUDIO_STATES:
        out["audio"] = data["audio"]
    if data.get("acodec") in AUDIO_CODECS:
        out["acodec"] = data["acodec"]
    acfg = data.get("acfg")
    if isinstance(acfg, str) and len(acfg) <= MAX_ACFG and all(c.isalnum() or c in "+/=" for c in acfg):
        out["acfg"] = acfg
    return out


def clean_control(data: dict) -> dict | None:
    """觀看端 → 手機的控制訊息：白名單 + 大小限制；不合格回 None。"""
    t = data.get("t")
    if t == "key":
        return {"t": "key"}
    if t == "gesture":
        pts = data.get("pts")
        if not isinstance(pts, list) or not pts:
            return None
        if len(pts) > MAX_PTS:
            pts = pts[:MAX_PTS - 1] + pts[-1:]
        out = []
        for p in pts:
            if not isinstance(p, list) or not 2 <= len(p) <= 3:
                return None
            vals = [_num(v) for v in p]
            if any(v is None for v in vals):
                return None
            out.append(vals)
        return {"t": "gesture", "pts": out}
    if t == "scroll":
        x, y, dy = _num(data.get("x")), _num(data.get("y")), _num(data.get("dy"))
        if x is None or y is None or dy is None:
            return None
        return {"t": "scroll", "x": x, "y": y, "dy": max(-10, min(10, int(dy)))}
    if t == "global":
        return {"t": "global", "action": data["action"]} if data.get("action") in GLOBAL_ACTIONS else None
    if t == "text":
        text = data.get("text")
        if not isinstance(text, str) or not text:
            return None
        return {"t": "text", "text": text[:MAX_TEXT]}
    if t == "keypress":
        return {"t": "keypress", "k": data["k"]} if data.get("k") in KEYPRESS_KEYS else None
    return None


def _parse(text) -> dict | None:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


async def _wait_sent(ws) -> None:
    """等這個 WebSocket 的使用者空間寫入緩衝清空：積壓留在轉送佇列 (會丟舊格)，不要藏在 aiohttp/asyncio 緩衝裡。"""
    tr = getattr(getattr(ws, "_writer", None), "transport", None)
    try:
        while tr is not None and not ws.closed and tr.get_write_buffer_size() > 0:
            await asyncio.sleep(SEND_POLL)
    except (AttributeError, RuntimeError):
        pass


class _Viewer:
    __slots__ = ("q", "need_key", "audio", "aq", "ev")

    def __init__(self, maxsize):
        self.q = asyncio.Queue(maxsize=maxsize)
        self.need_key = True   # 新觀看端要從關鍵影格開始，否則解碼器會花屏
        self.audio = False     # 觀看端開了喇叭 (v2.4)
        self.aq = asyncio.Queue(maxsize=AUDIO_QUEUE)   # 聲音另一個佇列：不參與視訊的丟格 / 關鍵格
        self.ev = asyncio.Event()                      # 有東西要送


class PhoneRelay:
    def __init__(self, on_change=None, *, queue_max: int = QUEUE_MAX):
        self.on_change = on_change
        self.queue_max = max(1, int(queue_max))
        self.info = {"online": False}
        self._phone = None
        self._viewers: dict = {}    # ws -> _Viewer
        self._tasks = set()         # 背景送出的工作 (保留參考避免被回收)
        self._last_key = -1e9       # 還沒等到的關鍵影格要求是何時送出的 (monotonic)；關鍵影格到了就重設
        self.dropped = 0            # 累計丟掉的影格數 (診斷 / 測試用)
        self.audio_dropped = 0      # 累計丟掉的聲音封包
        self._audio_on = False      # 上次告訴手機的聲音開關

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    # ------------------------------------------------------------ 內部工具

    def _changed(self):
        if self.on_change:
            try:
                self.on_change(dict(self.info))
            except Exception:
                log.exception("phone on_change 失敗")

    async def _send(self, ws, data):
        if ws is None or ws.closed:
            return
        try:
            await ws.send_str(json.dumps(data, ensure_ascii=False))
        except Exception:
            pass

    async def _to_phone(self, data):
        await self._send(self._phone, data)

    async def _to_viewers(self, data):
        for ws in list(self._viewers):
            await self._send(ws, data)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ 手機端

    async def handle_phone(self, ws, via: str) -> None:
        old, self._phone = self._phone, ws
        if old is not None and not old.closed:
            # 同時只接受一支手機：新的取代舊的 (背景關閉，不卡住新連線)
            self._spawn(old.close(message=b"replaced"))
        self.info = {"online": True, "via": via}
        log.info("手機開始分享畫面 · 經由%s", via)
        await self._send(ws, {"t": "via", "via": via})
        await self._send(ws, {"t": "viewers", "n": self.viewer_count})
        self._audio_on = False             # 新手機預設不擷取聲音：有觀看端開著喇叭才告訴它
        await self._sync_audio()
        await self._to_viewers({"t": "phone", **self.info})
        self._changed()
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if len(msg.data) >= FRAME_HEADER:
                        self._relay_frame(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    data = _parse(msg.data)
                    if data and data.get("t") == "info" and self._phone is ws:
                        self.info.update(clean_info(data))
                        await self._to_viewers({"t": "phone", **self.info})
                        self._changed()
        finally:
            if self._phone is ws:
                self._phone = None
                self.info = {"online": False}
                log.info("手機停止分享")
                await self._to_viewers({"t": "phone", **self.info})
                self._changed()

    def _request_key(self, gap: float = KEY_GAP) -> bool:
        """向手機要求關鍵影格；距上次要求不到 gap 秒就略過 (避免連續丟格時灌爆手機)。"""
        now = _now()
        if now - self._last_key < gap:
            return False
        self._last_key = now
        self._spawn(self._to_phone({"t": "key"}))
        return True

    @staticmethod
    def _flush(v) -> int:
        n = 0
        while not v.q.empty():
            v.q.get_nowait()
            n += 1
        return n

    async def _sync_audio(self):
        """有任何觀看端開喇叭就請手機擷取聲音；都沒有就停 (手機不錄、不送)。"""
        want = any(v.audio for v in self._viewers.values())
        if want != self._audio_on:
            self._audio_on = want
            await self._to_phone({"t": "audio", "on": want})

    def _relay_audio(self, data):
        for v in self._viewers.values():
            if not v.audio:
                continue
            if v.aq.full():
                v.aq.get_nowait()
                self.audio_dropped += 1
            v.aq.put_nowait(data)
            v.ev.set()

    def _relay_frame(self, data):
        if data[0] & AUDIO_FLAG:
            self._relay_audio(data)
            return
        is_key = data[0] & 1
        if is_key:
            # 要求已經滿足：限流只擋「還在等」的重複要求，之後再積壓要能立刻要下一格
            self._last_key = -1e9
        for v in self._viewers.values():
            if is_key:
                # 關鍵影格可獨立解碼：之前還沒送出的舊影格都沒用了，直接清掉跳到最新
                self.dropped += self._flush(v)
                v.need_key = False
                v.q.put_nowait(data)
                v.ev.set()
                continue
            if v.need_key:
                # 等關鍵影格中：非關鍵影格丟掉；等太久就再要求一次
                self.dropped += 1
                self._request_key(KEY_RETRY)
                continue
            if v.q.qsize() >= self.queue_max:
                # 這個觀看端跟不上 (積壓)：清掉積壓與這格，等下一個關鍵影格
                self.dropped += self._flush(v) + 1
                v.need_key = True
                self._request_key()
                continue
            v.q.put_nowait(data)
            v.ev.set()

    # ------------------------------------------------------------ 觀看端 (電腦)

    async def handle_viewer(self, ws) -> None:
        v = _Viewer(self.queue_max)
        self._viewers[ws] = v

        async def sender():
            try:
                while True:
                    while not v.aq.empty():           # 聲音封包小、先送 (不等視訊)
                        await ws.send_bytes(v.aq.get_nowait())
                    if not v.q.empty():
                        await ws.send_bytes(v.q.get_nowait())
                        await _wait_sent(ws)
                        continue
                    v.ev.clear()
                    if v.q.empty() and v.aq.empty():
                        await v.ev.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        task = asyncio.ensure_future(sender())
        try:
            await self._send(ws, {"t": "phone", **self.info})
            await self._to_phone({"t": "viewers", "n": self.viewer_count})
            self._last_key = _now()
            await self._to_phone({"t": "key"})
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = _parse(msg.data)
                if data and data.get("t") == "audio":     # 喇叭開關：彙總後告訴手機，不原樣轉送
                    v.audio = data.get("on") is True
                    if not v.audio:
                        while not v.aq.empty():
                            v.aq.get_nowait()
                    await self._sync_audio()
                    continue
                ctl = clean_control(data) if data else None
                if ctl is None:
                    continue
                if ctl["t"] == "key":
                    # 觀看頁解碼器重設：從下一個關鍵影格開始 (觀看端自己要的不限流)
                    v.need_key = True
                    self._last_key = _now()
                await self._to_phone(ctl)
        finally:
            task.cancel()
            self._viewers.pop(ws, None)
            await self._to_phone({"t": "viewers", "n": self.viewer_count})
            await self._sync_audio()

    # ------------------------------------------------------------ 關閉

    async def close_phone(self) -> None:
        """中斷手機 (重設配對 / 中斷所有連線時)；觀看端保留。"""
        ws = self._phone
        if ws is not None and not ws.closed:
            await ws.close(message=b"kicked")

    async def close_all(self) -> None:
        for ws in list(self._viewers) + ([self._phone] if self._phone is not None else []):
            if not ws.closed:
                try:
                    await ws.close(message=b"shutdown")
                except Exception:
                    pass
