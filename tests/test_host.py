"""Host 整合測試：offline、隨機空埠、假 grabber/controller、區網 listener 只綁 127.0.0.1。

不開通道、不發布 ntfy、不碰真實輸入、不讀寫登錄檔 (autostart 換成假的)。
"""
import hashlib
import io
import json
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.request

import pytest

from conftest import MONITORS, FakeController, FakeGrabber


def _free_base(span_local=11, span_lan=10):
    """找一組沒人用的埠：local..local+span_local 與 lan..lan+span_lan 都要能綁。"""
    import random
    for _ in range(50):
        local = random.randint(20000, 40000)
        lan = local + 100
        ports = [local, local + 1, lan]
        socks = []
        try:
            for p in ports:
                s = socket.socket()
                s.bind(("127.0.0.1", p))
                socks.append(s)
            return local, lan
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    pytest.skip("找不到可用的測試埠")


def _get(url, key=None, ctx=None, method="GET", body=None, headers=None):
    req = urllib.request.Request(url, method=method, data=body)
    if key:
        req.add_header("X-PD-Key", key)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def host_env(monkeypatch):
    from pocketdesk import autostart, capture, config, host, tunnel

    monkeypatch.setattr(capture, "list_monitors", lambda: [dict(m) for m in MONITORS])

    def no_tunnel(*a, **k):
        raise AssertionError("測試不可啟動通道")

    monkeypatch.setattr(tunnel, "Tunnel", no_tunnel)
    monkeypatch.setattr(tunnel, "find_cloudflared", lambda: None)
    reg = {"on": False, "set": []}
    monkeypatch.setattr(autostart, "is_enabled", lambda: reg["on"])
    monkeypatch.setattr(autostart, "set_enabled", lambda on: reg["set"].append(on))
    monkeypatch.setattr(host, "lan_ips", lambda: ["192.168.77.5"])
    from pocketdesk import webrtc
    encoders = []
    # 不在測試裡真的偵測/替換 aiortc 編碼器
    monkeypatch.setattr(webrtc, "install_encoder", lambda: encoders.append(1) or "libx264", raising=False)

    class TestHost(host.Host):
        LAN_HOST = "127.0.0.1"

        def _make_grabber(self, s):
            return FakeGrabber()

        def _make_controller(self):
            return FakeController()

    local, lan = _free_base()
    store = config.ConfigStore()
    store.load()
    store.update(local_port=local, lan_port=lan)
    hosts = []

    def make(**kw):
        h = TestHost(store, offline=True, **kw)
        hosts.append(h)
        return h

    def make_online(link=None):
        """非離線模式 (MQTT 交握/TURN 會啟用)，但不開通道、不真的發布、MQTT 用假的 link。"""
        from conftest import FakeLink
        from pocketdesk import pairing
        lk = link or FakeLink()

        class OnlineHost(TestHost):
            def _make_mqtt(self):
                return lk

            def _make_publisher(self, s):
                return pairing.Publisher(s.pair_code, self._location, enabled=False, mqtt=self.mqtt)

            def _want_tunnel(self, s):
                return False

        h = OnlineHost(store)
        hosts.append(h)
        return h

    yield {"make": make, "make_online": make_online, "store": store, "local": local, "lan": lan, "reg": reg,
           "encoders": encoders}
    for h in hosts:
        h.stop()


def test_host_lifecycle(host_env):
    store = host_env["store"]
    h = host_env["make"]()
    events, sess = [], []
    h.on_event = lambda t, m: events.append((t, m))
    h.on_sessions_changed = sess.append
    h.start()
    st = h.status()
    L, T, N = host_env["local"], host_env["local"] + 1, host_env["lan"]
    assert st["ports"] == {"local": L, "tunnel": T, "lan": N}
    assert st["tunnel"]["state"] == "disabled" and h.tunnel is None
    assert st["publish"]["enabled"] is False
    assert st["lan_urls"] == [f"https://192.168.77.5:{N}"]
    assert "access_key" not in st["settings"] and "turn_pass" not in st["settings"]
    assert "cf_turn_token" not in st["settings"]
    assert st["turn"] == {"configured": False, "ok": False, "error": None, "expires": None, "provider": None,
                          "saved": {"cloudflare": False, "metered": False}}
    assert "metered_key" not in st["settings"] and st["settings"]["metered_app"] == ""
    assert st["mqtt"]["enabled"] is False            # offline 不連 broker
    assert host_env["encoders"] == [1]               # 啟動時偵測編碼器一次
    key = store.settings.access_key

    # 區網 HTTPS：憑證指紋 = status 指紋 (App 釘選的就是這個)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", N), timeout=5) as raw:
        with ctx.wrap_socket(raw, server_hostname="127.0.0.1") as s:
            der = s.getpeercert(binary_form=True)
    assert hashlib.sha256(der).hexdigest() == h.fingerprint == st["fingerprint"]
    code, body = _get(f"https://127.0.0.1:{N}/ping", ctx=ctx)
    assert code == 200 and json.loads(body)["app"] == "PocketDesk"
    assert _get(f"https://127.0.0.1:{N}/api/config", ctx=ctx)[0] == 401
    assert _get(f"https://127.0.0.1:{N}/api/config", key, ctx=ctx)[0] == 200
    assert _get(f"https://127.0.0.1:{N}/api/admin/status", key, ctx=ctx)[0] == 404
    assert _get(f"http://127.0.0.1:{T}/api/admin/status", key)[0] == 404
    code, body = _get(f"http://127.0.0.1:{L}/api/admin/status", key)
    assert code == 200 and json.loads(body)["fingerprint"] == h.fingerprint

    # 設定即時套用
    code, _ = _get(f"http://127.0.0.1:{L}/api/admin/settings", key, method="POST",
                   body=json.dumps({"fps": 15, "quality": "sharp", "allow_control": False}).encode())
    assert code == 200
    assert ("fps", 15) in h.grabber.calls and ("max_size", 1920, 1080) in h.grabber.calls
    store.update(fps=0)                  # 0 = 跟隨畫質 (清晰 = 30fps)
    assert h.grabber.calls[-1] == ("fps", 30)
    assert h.controller.enabled is False
    store.update(lan_port=N + 500)
    assert h.status()["restart_required"] is True
    store.update(lan_port=N)
    assert h.status()["restart_required"] is False
    store.update(internet=False)
    store.update(internet=True)
    assert h.tunnel is None          # offline 不開通道
    store.update(autostart=True)
    assert host_env["reg"]["set"] == [True]

    # fallback session + 從其他執行緒 kick
    code, _ = _get(f"http://127.0.0.1:{L}/api/input", key, method="POST", body=b"[]",
                   headers={"X-PD-Session": "host-test-session"})
    assert code == 204
    assert [s["id"] for s in h.status()["sessions"]] == ["host-test-session"]
    h.kick("host-test-session")
    assert h.status()["sessions"] == []
    code, body = _get(f"http://127.0.0.1:{L}/api/config", key, headers={"X-PD-Session": "host-test-session"})
    assert code == 403 and json.loads(body)["error"] == "kicked"

    # 重設配對：舊金鑰立即失效
    h.reset_pairing()
    time.sleep(0.1)
    assert _get(f"http://127.0.0.1:{L}/api/admin/status", key)[0] == 401
    new = store.settings.access_key
    assert _get(f"http://127.0.0.1:{L}/api/admin/status", new)[0] == 200
    assert h.admin_url() == f"http://127.0.0.1:{L}/admin#k={new}"

    h.stop()
    h.stop()                         # 可重入
    assert not h._thread.is_alive()
    for p in (L, T, N):              # 埠已釋放
        s = socket.socket()
        s.bind(("127.0.0.1", p))
        s.close()


def test_host_port_fallback(host_env):
    L = host_env["local"]
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", L))
    blocker.listen()
    try:
        h = host_env["make"]()
        h.start()
        st = h.status()
        assert st["ports"]["local"] == L + 1 and st["ports"]["tunnel"] == L + 2
        h.stop()
    finally:
        blocker.close()


def test_host_syncs_autostart_from_registry(host_env):
    host_env["reg"]["on"] = True     # 安裝程式寫了 Run 機碼
    h = host_env["make"]()
    h.start()
    assert host_env["store"].settings.autostart is True
    assert host_env["reg"]["set"] == []      # 只同步設定，不回頭改登錄檔
    h.stop()


# ---------------------------------------------------------------- 審查修正

def test_is_private_matches_app_rules():
    from pocketdesk import host
    for ip in ("192.168.1.5", "10.0.0.2", "172.16.0.1", "172.31.255.1"):
        assert host._is_private(ip), ip
    # Python is_private 為 True 但 App 不接受的網段 (VPN/TUN fake-ip、文件用、保留)
    for ip in ("198.18.0.1", "192.0.0.2", "192.0.2.1", "240.0.0.1", "127.0.0.1", "169.254.1.1",
               "100.64.0.1", "8.8.8.8", "fe80::1", "bad"):
        assert not host._is_private(ip), ip


def test_location_passes_validate_payload(host_env, monkeypatch):
    from pocketdesk import host, pairing
    monkeypatch.setattr(host, "lan_ips", lambda: [f"192.168.1.{i}" for i in range(1, 12)])
    h = host_env["make"]()
    h.start()
    info = h._location()
    assert info.pop("_code") == host_env["store"].settings.pair_code
    assert len(info["lan"]) == host.MAX_LAN
    out = pairing.validate_payload(dict(info, v=2, ts=int(time.time())))
    assert out["lan"] == info["lan"] and out["key"] == host_env["store"].settings.access_key
    h.stop()


def test_lan_urls_refresh(host_env, monkeypatch):
    from pocketdesk import host
    h = host_env["make"]()
    h.start()
    N = host_env["lan"]
    assert h.lan_urls == [f"https://192.168.77.5:{N}"]
    notified = []
    monkeypatch.setattr(h.publisher, "notify", lambda: notified.append(1))
    monkeypatch.setattr(host, "lan_ips", lambda: ["10.0.0.9", "192.168.77.5"])
    assert h._call_in_loop(h.refresh_lan) is True
    assert h.status()["lan_urls"] == [f"https://10.0.0.9:{N}", f"https://192.168.77.5:{N}"]
    assert notified == [1]
    assert h._call_in_loop(h.refresh_lan) is False      # 沒變就不重發
    assert notified == [1]
    h.stop()


def test_stale_tunnel_callbacks_ignored(host_env, monkeypatch):
    from pocketdesk import tunnel

    class FakeTunnel:
        def __init__(self, port, on_url, on_state):
            self.on_url, self.on_state, self.state = on_url, on_state, "starting"

    monkeypatch.setattr(tunnel, "Tunnel", FakeTunnel)
    h = host_env["make"]()
    events = []
    h.on_event = lambda t, m: events.append(t)
    old = h._make_tunnel()
    new = h._make_tunnel()
    h.tunnel = new
    old.on_url("https://old.trycloudflare.com")        # 已停掉的 Tunnel 晚到
    old.on_state("error:boom")
    assert h.tunnel_url is None and events == []
    new.on_url("https://new.trycloudflare.com")
    assert h.tunnel_url == "https://new.trycloudflare.com"
    assert h._location()["tunnel"] == "https://new.trycloudflare.com"
    h.tunnel = None                                     # 關掉外網：不再發布舊網址
    assert h._location()["tunnel"] is None


# ---------------------------------------------------------------- v2.1：MQTT 交握 / Cloudflare TURN

class FakeTurn:
    instances = []
    provider = "cloudflare"

    def __init__(self, key_id, token, ttl=86400):
        self.key_id, self.token = key_id, token
        self.expires = None
        self.error = None
        self.calls = 0
        self.fail = token == "bad"
        FakeTurn.instances.append(self)

    def get_ice(self):
        self.calls += 1
        if self.fail:
            self.error = "金鑰 ID 或權杖錯誤 (HTTP 401)"
            return []
        self.expires = int(time.time()) + 86400 + self.calls      # 每次「更新」到期時間都變
        return [{"urls": ["turn:turn.cloudflare.com:3478?transport=udp",
                          "turns:turn.cloudflare.com:5349?transport=tcp"],
                 "username": "user-%d" % self.calls, "credential": "cred"}]

    def test(self):
        n = len(self.get_ice())
        return {"ok": True, "servers": n} if n else {"ok": False, "error": self.error, "servers": 0}

    def status(self):
        return {"configured": True, "ok": bool(self.expires) and not self.fail, "error": self.error,
                "expires": self.expires}


@pytest.fixture
def fake_turn(monkeypatch):
    from pocketdesk import turn
    FakeTurn.instances = []
    monkeypatch.setattr(turn, "CloudflareTurn", FakeTurn)
    return FakeTurn


def _wait(pred, timeout=5.0):
    deadline = time.time() + timeout
    while not pred():
        if time.time() > deadline:
            raise AssertionError("逾時")
        time.sleep(0.01)


def test_host_mqtt_signaling(host_env, monkeypatch):
    """Host 用 (假) MQTT link：App 經 MQTT 送加密 offer → 主機 loop 建 session → 加密 answer。"""
    from conftest import FakeBroker, FakeLink, FakePC
    from pocketdesk import pairing, webrtc

    async def fake_answer(offer, track, ice, audio_track=None):
        return FakePC(), {"sdp": "answer-sdp", "type": "answer"}

    monkeypatch.setattr(webrtc, "answer", fake_answer)
    monkeypatch.setattr(webrtc, "ScreenTrack", lambda g, f: "track")
    broker = FakeBroker()
    link = FakeLink(broker)
    store = host_env["store"]
    h = host_env["make_online"](link)
    try:
        h.start()
        assert link.started and h.signaler is not None
        assert h.publisher.mqtt is link
        st = h.status()
        assert st["mqtt"] == {"enabled": True, "ok": True, "error": None, "signaling": True}
        code = store.settings.pair_code
        topic, key = pairing.derive(code)
        base = pairing.mqtt_base(topic)
        assert base + "/sig/h" in link.subs
        app = FakeLink(broker)
        replies = []
        app.subscribe(base + "/sig/c/" + "e" * 16, lambda t, p: replies.append(pairing.sig_decrypt(key, p.decode())))

        def send(**kw):
            m = {"t": "offer", "id": secrets.token_hex(8), "cid": "e" * 16, "ts": int(time.time()),
                 "sdp": "v=0", "device": "Pixel 9"}
            m.update(kw)
            app.publish(base + "/sig/h", pairing.sig_encrypt(key, m))
            return m

        m = send()
        _wait(lambda: replies)
        assert replies[0]["t"] == "answer" and replies[0]["id"] == m["id"]
        sessions = h.status()["sessions"]
        assert [s["id"] for s in sessions] == [replies[0]["session"]]
        assert sessions[0]["ip"] == "mqtt" and sessions[0]["device"] == "Pixel 9"

        # 關掉外網：MQTT 交握回 busy
        store.update(internet=False)
        assert h.status()["mqtt"]["signaling"] is False
        send()
        _wait(lambda: len(replies) == 2)
        assert replies[1]["error"] == "busy"
        store.update(internet=True)

        # 重設配對：改訂新主題，舊頻道沒人回
        h.reset_pairing()
        new_topic, new_key = pairing.derive(store.settings.pair_code)
        _wait(lambda: pairing.mqtt_base(new_topic) + "/sig/h" in link.subs)
        assert base + "/sig/h" not in link.subs
        assert h.status()["sessions"] == []             # 重設配對踢掉所有連線
    finally:
        h.stop()
    assert link.stopped


def test_host_turn_location_and_status(host_env, fake_turn):
    from pocketdesk import pairing
    store = host_env["store"]
    store.update(cf_turn_key_id="abc123", cf_turn_token="secret-token")
    h = host_env["make_online"]()
    h.start()
    try:
        assert isinstance(h.turn, FakeTurn) and h.turn.token == "secret-token"
        _wait(lambda: h.turn.calls >= 1)                 # 啟動時先取一次憑證
        st = h.status()
        assert st["turn"]["configured"] is True and st["turn"]["ok"] is True and st["turn"]["expires"]
        assert st["turn"]["provider"] == "cloudflare"
        assert "cf_turn_token" not in st["settings"] and st["settings"]["cf_turn_key_id"] == "abc123"
        assert "secret-token" not in json.dumps(st)
        info = h._location()
        info.pop("_code")
        out = pairing.validate_payload(dict(info, v=2, ts=int(time.time())))
        assert out["ice"] and out["ice"][0]["urls"][0].startswith("turn:")
        # /api/config 也拿得到 TURN
        L = host_env["local"]
        code, body = _get(f"http://127.0.0.1:{L}/api/config", store.settings.access_key)
        ice = json.loads(body)["iceServers"]
        assert any(u.startswith("turn:turn.cloudflare.com") for s in ice for u in s["urls"])
        # 控制台測試
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        assert code == 200 and json.loads(body) == {"ok": True, "servers": 1}
        # 關掉外網：不提供 TURN
        store.update(internet=False)
        assert "ice" not in h._location()
        store.update(internet=True)
        # 換成錯的權杖 → 狀態顯示錯誤；測試回報失敗
        store.update(cf_turn_token="bad")
        _wait(lambda: h.turn.token == "bad")
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        res = json.loads(body)
        assert res["ok"] is False and "401" in res["error"] and res["servers"] == 0
        # 清掉設定 → 未設定
        store.update(cf_turn_key_id="", cf_turn_token="")
        assert h.turn is None and h.status()["turn"]["configured"] is False
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        assert json.loads(body)["ok"] is False
    finally:
        h.stop()


def test_host_turn_refresh_republishes(host_env, fake_turn, monkeypatch):
    from pocketdesk import host
    monkeypatch.setattr(host, "TURN_CHECK", 0.05)
    store = host_env["store"]
    store.update(cf_turn_key_id="abc123", cf_turn_token="tok")
    h = host_env["make_online"]()
    h.start()
    try:
        notified = []
        monkeypatch.setattr(h.publisher, "notify", lambda: notified.append(1))
        _wait(lambda: len(notified) >= 2)              # 憑證到期時間變了 → 重發位置
        h._location()                                   # 發布後記下到期時間
    finally:
        h.stop()


# ---------------------------------------------------------------- v2.1.1：Open Relay (Metered) TURN

M_KEY = "MeteredSecret_Key-42"
METERED_RESP = [
    {"urls": "stun:stun.relay.metered.ca:80"},
    {"urls": "turn:global.relay.metered.ca:80", "username": "mu", "credential": "mc"},
    {"urls": "turn:global.relay.metered.ca:80?transport=tcp", "username": "mu", "credential": "mc"},
    {"urls": "turn:global.relay.metered.ca:443", "username": "mu", "credential": "mc"},
    {"urls": "turns:global.relay.metered.ca:443?transport=tcp", "username": "mu", "credential": "mc"},
]


@pytest.fixture
def metered_net(monkeypatch):
    """假的 Metered API：只攔 *.metered.live，其他 (測試自己打本機 listener) 照常。"""
    from pocketdesk import turn
    real = urllib.request.urlopen
    net = {"calls": [], "fail": None}

    def fake(req, *a, **k):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if ".metered.live/" not in url:
            return real(req, *a, **k)
        net["calls"].append(url)
        if net["fail"]:
            raise urllib.error.HTTPError(url, net["fail"], "err", {}, None)

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *e):
                self.close()
        return R(json.dumps(METERED_RESP).encode())

    monkeypatch.setattr(turn.urllib.request, "urlopen", fake)
    return net


def test_host_turn_provider_selection(host_env, fake_turn, monkeypatch):
    from pocketdesk import host, turn
    store = host_env["store"]
    h = host_env["make"]()
    # 都沒設定 → None
    assert h._make_turn(store.settings) is None
    # 只有 Metered
    s = store.update(metered_app="MyApp", metered_key=M_KEY)
    t = h._make_turn(s)
    assert isinstance(t, turn.MeteredTurn) and t.app == "myapp" and t.provider == "metered"
    # 兩個都有 → Cloudflare 優先
    s = store.update(cf_turn_key_id="abc123", cf_turn_token="tok")
    assert isinstance(h._make_turn(s), FakeTurn)
    # Metered 只有 App 名稱 → 不算設定
    s = store.update(cf_turn_key_id="", cf_turn_token="", metered_key="")
    assert h._make_turn(s) is None
    assert "metered_key" in host.HIDDEN_SETTINGS
    assert {"metered_app", "metered_key"} <= host.TURN_KEYS


def test_host_turn_test_does_not_restore_removed_provider(host_env, fake_turn, metered_net, monkeypatch):
    # 測試進行中使用者移除了設定 → 測試成功也不能把舊的供應商裝回去
    from pocketdesk import turn
    store = host_env["store"]
    store.update(metered_app="my-app", metered_key=M_KEY)
    h = host_env["make"]()
    h.start()

    class Racy:
        provider = "metered"
        error = None
        expires = None

        def test(self):
            store.update(metered_app="", metered_key="")   # 模擬另一個分頁按了清除
            return {"ok": True, "servers": 1}

    try:
        assert isinstance(h.turn, turn.MeteredTurn)
        real = h._make_turn
        monkeypatch.setattr(h, "_make_turn", lambda s: Racy() if h._turn_choice(s) else None)
        res = h.turn_test()
        monkeypatch.setattr(h, "_make_turn", real)
        assert res["ok"] is True
        assert h.turn is None and h._turn_sel is None
    finally:
        h.stop()


def test_host_metered_status_location_and_switch(host_env, fake_turn, metered_net):
    from pocketdesk import pairing, turn
    store = host_env["store"]
    store.update(metered_app="my-app", metered_key=M_KEY)
    h = host_env["make_online"]()
    h.start()
    try:
        assert isinstance(h.turn, turn.MeteredTurn)
        _wait(lambda: h.status()["turn"]["ok"])            # 啟動時先取一次憑證
        st = h.status()
        assert st["turn"]["provider"] == "metered" and st["turn"]["configured"] is True
        assert st["turn"]["saved"] == {"cloudflare": False, "metered": True}
        assert "metered_key" not in st["settings"] and st["settings"]["metered_app"] == "my-app"
        assert M_KEY not in json.dumps(st, ensure_ascii=False)
        # 位置訊息：合併成一組，turns:443 還在，且符合格式限制
        info = h._location()
        info.pop("_code")
        out = pairing.validate_payload(dict(info, v=2, ts=int(time.time())))
        urls = [u for srv in out["ice"] for u in srv["urls"]]
        assert "turns:global.relay.metered.ca:443?transport=tcp" in urls
        assert len(out["ice"]) <= pairing.MAX_ICE
        # /api/admin/turn-test 測試使用中的 Metered
        L = host_env["local"]
        n = len(metered_net["calls"])
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        assert code == 200 and json.loads(body) == {"ok": True, "servers": 2}
        assert len(metered_net["calls"]) == n + 1 and "my-app.metered.live" in metered_net["calls"][-1]
        # 錯的 API Key：錯誤訊息不含金鑰與網址
        metered_net["fail"] = 401
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        res = json.loads(body)
        assert res["ok"] is False and "401" in res["error"] and M_KEY not in res["error"]
        assert "metered.live" not in res["error"]
        metered_net["fail"] = None
        # 加上 Cloudflare → 改用 Cloudflare；之後改 Metered 設定不影響使用中的 Cloudflare
        store.update(cf_turn_key_id="abc123", cf_turn_token="tok")
        assert isinstance(h.turn, FakeTurn) and h.status()["turn"]["provider"] == "cloudflare"
        cf = h.turn
        store.update(metered_key="Other_Key")
        assert h.turn is cf
        assert h.status()["turn"]["saved"] == {"cloudflare": True, "metered": True}
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        assert json.loads(body) == {"ok": True, "servers": 1}            # 測的是 Cloudflare (FakeTurn)
        # 移除 Cloudflare → 回到 Metered
        store.update(cf_turn_key_id="", cf_turn_token="")
        assert isinstance(h.turn, turn.MeteredTurn) and h.status()["turn"]["provider"] == "metered"
        # 清除 Metered → 沒有 TURN
        store.update(metered_app="", metered_key="")
        st = h.status()["turn"]
        assert h.turn is None and st["provider"] is None and st["configured"] is False
        code, body = _get(f"http://127.0.0.1:{L}/api/admin/turn-test", store.settings.access_key,
                          method="POST", body=b"{}")
        res = json.loads(body)
        assert res["ok"] is False and "Open Relay" in res["error"]
    finally:
        h.stop()


def test_lan_ips_excludes_virtual_adapters(monkeypatch):
    """v2.3：VMware / Hyper-V / WSL / VirtualBox / Docker 等虛擬網卡的私有位址不放進區網清單；
    預設路由那張即使名稱像虛擬網卡 (Hyper-V 外部交換器) 也保留；lan_detail 標示 excluded。"""
    from pocketdesk import host
    adapters = [
        ("192.168.1.20", "Intel(R) Wi-Fi 6E AX211 160MHz"),
        ("192.168.56.1", "VirtualBox Host-Only Ethernet Adapter"),
        ("192.168.80.1", "VMware Virtual Ethernet Adapter for VMnet8"),
        ("172.20.48.1", "vEthernet (WSL (Hyper-V firewall))"),
        ("172.17.0.1", "vEthernet (Default Switch)"),
        ("10.0.75.1", "Docker NAT"),
        ("10.0.0.8", "Realtek PCIe GbE Family Controller"),
        ("100.101.102.103", "Tailscale"),
    ]
    monkeypatch.setattr(host, "_adapter_ips", lambda: list(adapters))
    monkeypatch.setattr(host, "_host_ips", lambda: [ip for ip, _ in adapters])
    monkeypatch.setattr(host, "_default_route_ip", lambda: "192.168.1.20")
    ips = host.lan_ips()
    assert ips == ["192.168.1.20", "10.0.0.8"]
    detail = {d["ip"]: d for d in host.lan_detail(ips)}
    assert detail["192.168.1.20"]["lan"] is True and "excluded" not in detail["192.168.1.20"]
    for ip in ("192.168.56.1", "192.168.80.1", "172.20.48.1", "172.17.0.1", "10.0.75.1"):
        assert detail[ip] == {"ip": ip, "iface": dict(adapters)[ip], "lan": False, "excluded": "virtual"}, ip
    assert "excluded" not in detail["100.101.102.103"]          # 非私有網段：本來就不算區網，不標示
    assert "排除:虛擬網卡" in host._detail_text(list(detail.values()))
    # 預設路由走 Hyper-V 外部交換器 (vEthernet 包住實體網卡)：仍保留
    monkeypatch.setattr(host, "_default_route_ip", lambda: "172.17.0.1")
    assert host.lan_ips() == ["172.17.0.1", "192.168.1.20", "10.0.0.8"]
    # 名稱判斷
    for name in ("Hyper-V Virtual Ethernet Adapter", "Npcap Loopback Adapter", "vmnet1", "WSL"):
        assert host.is_virtual_iface(name), name
    for name in ("Wi-Fi", "Ethernet", "Microsoft Wi-Fi Direct Virtual Adapter", ""):
        assert not host.is_virtual_iface(name), name
    # Hyper-V 網卡：172.16/12 (Default Switch / WSL) 才排除；192.168 / 10 是外部交換器上的真實區網
    assert host.is_virtual_iface("Hyper-V Virtual Ethernet Adapter", "172.29.160.1")
    assert not host.is_virtual_iface("Hyper-V Virtual Ethernet Adapter #2", "192.168.1.50")
    assert not host.is_virtual_iface("vEthernet (External)", "10.1.2.3")
    assert host.is_virtual_iface("VMware Virtual Ethernet Adapter for VMnet1", "192.168.1.50")


def test_lan_ips_keeps_hyperv_external_switch(monkeypatch):
    """Windows 上 Hyper-V 外部交換器的實體網卡名稱是 "Hyper-V Virtual Ethernet Adapter"：
    預設路由在別張網卡 (全通道 VPN) 或沒有預設路由時，真實區網位址也不能被丟掉。"""
    from pocketdesk import host
    adapters = [
        ("192.168.1.50", "Hyper-V Virtual Ethernet Adapter #2"),   # 外部交換器 (真的 Wi-Fi)
        ("172.29.160.1", "Hyper-V Virtual Ethernet Adapter"),      # Default Switch
        ("10.8.0.2", "WireGuard Tunnel"),                          # 全通道 VPN (預設路由)
    ]
    monkeypatch.setattr(host, "_adapter_ips", lambda: list(adapters))
    monkeypatch.setattr(host, "_host_ips", lambda: [ip for ip, _ in adapters])
    monkeypatch.setattr(host, "_default_route_ip", lambda: "10.8.0.2")
    assert host.lan_ips() == ["10.8.0.2", "192.168.1.50"]
    detail = {d["ip"]: d for d in host.lan_detail(host.lan_ips())}
    assert detail["172.29.160.1"]["excluded"] == "virtual"
    assert "excluded" not in detail["192.168.1.50"]
    # 沒有預設路由 (離線區網)：一樣保留
    monkeypatch.setattr(host, "_default_route_ip", lambda: None)
    assert host.lan_ips() == ["192.168.1.50", "10.8.0.2"]
    # 只剩被排除的虛擬網卡位址：退回包含它們，總比完全沒有區網網址好
    only = [("192.168.56.1", "VirtualBox Host-Only Ethernet Adapter"),
            ("172.29.160.1", "Hyper-V Virtual Ethernet Adapter")]
    monkeypatch.setattr(host, "_adapter_ips", lambda: list(only))
    monkeypatch.setattr(host, "_host_ips", lambda: [ip for ip, _ in only])
    assert host.lan_ips() == ["192.168.56.1", "172.29.160.1"]
