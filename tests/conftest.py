"""共用測試工具：暫存 POCKETDESK_HOME、假 grabber / controller / WebRTC、aiohttp TestClient 工廠。

測試不碰螢幕、網路、真實輸入、剪貼簿，也不綁固定埠 (TestServer 用隨機埠)。
"""
import asyncio
import inspect
import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def pd_home(tmp_path, monkeypatch):
    """每個測試獨立的設定資料夾。"""
    home = tmp_path / "pdhome"
    home.mkdir()
    monkeypatch.setenv("POCKETDESK_HOME", str(home))
    return home


# ---------------------------------------------------------------- 假元件

MONITORS = [
    {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "primary": True},
    {"index": 2, "left": 1920, "top": 0, "width": 1280, "height": 1024, "primary": False},
]


class FakeGrabber:
    def __init__(self):
        self.frame = None
        self.frame_id = 0
        self.monitor = dict(MONITORS[0])
        self.on_new_frame = None
        self.demands = 0
        self.calls = []

    def push(self):
        """模擬擷取執行緒產生新影格。"""
        self.frame = object()
        self.frame_id += 1
        if self.on_new_frame:
            self.on_new_frame()

    def demand(self):
        self.demands += 1

    def jpeg(self, quality, width):
        self.calls.append(("jpeg", quality, width))
        if self.frame is None:
            return self.frame_id, None
        return self.frame_id, b"\xff\xd8fake-jpeg-%d" % self.frame_id

    def set_monitor(self, i):
        self.calls.append(("monitor", i))

    def set_fps(self, f):
        self.calls.append(("fps", f))

    def set_max_width(self, w):
        self.calls.append(("max_width", w))

    def set_max_size(self, w, h):
        self.calls.append(("max_size", w, h))

    def start(self):
        pass

    def stop(self):
        self.calls.append(("stop",))


class FakeController:
    def __init__(self):
        self.enabled = True
        self.events = []
        self.owners = []
        self.released = 0
        self.release_owners = []
        self.cursor_pos = (0.25, 0.75)
        self.block = None

    def cursor(self):
        return self.cursor_pos

    def input_block(self):
        return self.block

    def handle(self, ev, owner=None):
        self.events.append(ev)
        self.owners.append(owner)

    def release_all(self, owner=None):
        self.released += 1
        self.release_owners.append(owner)


class _Emitter:
    def __init__(self):
        self.handlers = {}

    def on(self, name, fn=None):
        def deco(f):
            self.handlers.setdefault(name, []).append(f)
            return f
        return deco(fn) if fn is not None else deco

    async def emit(self, name, *args):
        for f in self.handlers.get(name, []):
            r = f(*args)
            if inspect.isawaitable(r):
                await r


class FakeChannel(_Emitter):
    def __init__(self, label="input"):
        super().__init__()
        self.label = label
        self.readyState = "open"
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)


class FakePC(_Emitter):
    def __init__(self):
        super().__init__()
        self.connectionState = "new"
        self.closed = False

    async def set_state(self, state):
        self.connectionState = state
        await self.emit("connectionstatechange")

    async def close(self):
        self.closed = True
        if self.connectionState != "closed":
            await self.set_state("closed")


# ---------------------------------------------------------------- server 環境

class Env:
    def __init__(self, server, store, grabber, controller, relay):
        self.server = server
        self.store = store
        self.grabber = grabber
        self.controller = controller
        self.relay = relay
        self.events = []          # on_event (title, msg)
        self.session_updates = []
        self.pcs = []
        self.clipboard = {"text": "hello 剪貼簿"}
        self.actions = []

    @property
    def key(self):
        return self.store.settings.access_key

    def h(self, **extra):
        return {"X-PD-Key": self.key, **extra}


@pytest.fixture
def env(monkeypatch, tmp_path):
    from pocketdesk import capture, config, paths, webrtc, winput
    from pocketdesk.phone_relay import PhoneRelay
    from pocketdesk.server import Server

    # 靜態檔改用暫存資料夾的假頁面，不依賴 web/ 的實際內容
    web = tmp_path / "webres"
    (web / "web").mkdir(parents=True)
    for name in ("client.html", "admin.html", "phone.html"):
        (web / "web" / name).write_text(f"<!doctype html><title>{name}</title>", encoding="utf-8")
    (web / "web" / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (web / "web" / "secret.txt").write_text("nope", encoding="utf-8")
    monkeypatch.setattr(paths, "resource_path", lambda *p: web.joinpath(*p))
    monkeypatch.setattr(capture, "list_monitors", lambda: [dict(m) for m in MONITORS])

    store = config.ConfigStore()
    store.load()
    grabber, controller, relay = FakeGrabber(), FakeController(), PhoneRelay()
    holder = {}

    def status():
        s = store.settings
        return {"version": "2.0.0", "pair_code": s.pair_code, "settings": {"fps": s.fps},
                "sessions": [x.to_dict() for x in holder["env"].server.sessions.values()]}

    server = Server(store=store, grabber=grabber, controller=controller, relay=relay,
                    get_status=status,
                    on_sessions_changed=lambda lst: e.session_updates.append(lst),
                    on_event=lambda t, m: e.events.append((t, m)),
                    admin_actions={"open_logs": lambda: e.actions.append("open_logs"),
                                   "quit": lambda: e.actions.append("quit")})
    e = holder["env"] = Env(server, store, grabber, controller, relay)

    async def fake_answer(offer, track, ice, audio_track=None):
        if "bad" in offer["sdp"]:
            raise ValueError("bad sdp")
        pc = FakePC()
        e.pcs.append(pc)
        return pc, {"sdp": "answer-sdp", "type": "answer"}

    monkeypatch.setattr(webrtc, "answer", fake_answer)
    monkeypatch.setattr(webrtc, "ScreenTrack", lambda grabber, fps_getter: ("track", grabber, fps_getter))
    monkeypatch.setattr(winput, "get_clipboard_text", lambda: e.clipboard["text"])
    monkeypatch.setattr(winput, "set_clipboard_text", lambda t: e.clipboard.__setitem__("text", t))
    return e


@pytest_asyncio.fixture
async def make_client(env):
    """make_client(local=True) → 已啟動的 TestClient；via 指定 remote app 的 lan / tunnel。"""
    from aiohttp.test_utils import TestClient, TestServer

    clients = []

    async def factory(local=True, via="lan"):
        app = env.server.local_app() if local else env.server.remote_app(via=via)
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        return client

    yield factory
    for c in reversed(clients):
        await c.close()
    await env.server.close()
    await asyncio.sleep(0)


# ---------------------------------------------------------------- 假 MQTT (記憶體 broker，不連網)

class FakeBroker:
    """記憶體 MQTT broker：retained 訊息 + 精確主題訂閱 (同步遞送)。"""

    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.retained = {}
        self.links = []
        self.log = []             # (topic, payload, qos, retain)

    def deliver(self, topic, payload, qos, retain):
        with self.lock:
            self.log.append((topic, payload, qos, retain))
            if retain:
                if payload:
                    self.retained[topic] = payload
                else:
                    self.retained.pop(topic, None)
            targets = [h for link in self.links if link.connected
                       for t, h in list(link.subs.items()) if t == topic]
        for h in targets:
            h(topic, payload)


class FakeLink:
    """mqtt.MqttLink 的替身 (同介面)。"""

    def __init__(self, broker=None, connected=True):
        self.broker = broker or FakeBroker()
        self.broker.links.append(self)
        self.connected = connected
        self.error = None
        self.subs = {}
        self.callbacks = []
        self.published = []
        self.started = self.stopped = False
        self.fail_publish = False

    def add_on_connect(self, fn):
        self.callbacks.append(fn)

    def status(self):
        return {"ok": self.connected, "error": self.error, "since": None}

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.connected = False

    def connect(self):
        self.connected = True
        for fn in list(self.callbacks):
            fn()

    def subscribe(self, topic, handler, qos=1):
        self.subs[topic] = handler

    def unsubscribe(self, topic):
        self.subs.pop(topic, None)

    def publish(self, topic, payload, qos=0, retain=False, wait=0):
        if not self.connected or self.fail_publish:
            return False
        if isinstance(payload, str):
            payload = payload.encode()
        self.published.append((topic, payload, qos, retain))
        self.broker.deliver(topic, payload, qos, retain)
        return True
