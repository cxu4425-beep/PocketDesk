"""server.py：用假 grabber / controller / WebRTC 建 app，以 aiohttp TestClient 測 (SPEC §11)。"""
import asyncio
import json
import time

import aiohttp
import pytest

from pocketdesk import __version__, security, server as srv
from pocketdesk.server import sanitize_filename

from conftest import FakeChannel

SID = "sess-abcdefgh"


# ---------------------------------------------------------------- 公開頁面 / 標頭

async def test_public_pages_and_csp(make_client):
    c = await make_client(local=False)
    r = await c.get("/")
    assert r.status == 200
    assert "client.html" in await r.text()
    assert r.headers["Content-Security-Policy"] == srv.CSP
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"


async def test_static_whitelist(make_client):
    c = await make_client(local=False)
    r = await c.get("/static/icon.svg")
    assert r.status == 200 and r.content_type == "image/svg+xml"
    for path in ("/static/secret.txt", "/static/client.html", "/static/..%2Fweb%2Fsecret.txt",
                 "/static/%2e%2e/secret.txt"):
        r = await c.get(path)
        assert r.status == 404, path


async def test_ping_public(make_client, env):
    c = await make_client(local=False)
    r = await c.get("/ping")
    assert r.status == 200
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert await r.json() == {"app": "PocketDesk", "version": __version__, "name": env.store.settings.device_name}


async def test_api_headers(make_client, env):
    c = await make_client(local=False)
    r = await c.get("/api/config", headers=env.h())
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    r = await c.get("/api/config")
    assert r.status == 401
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Referrer-Policy"] == "no-referrer"


# ---------------------------------------------------------------- 驗證

async def test_unauthorized(make_client, env):
    c = await make_client(local=False)
    for headers in ({}, {"X-PD-Key": "wrong"}, {"X-PD-Key": ""}, {"X-PD-Key": env.key + "x"},
                    {"X-PD-Key": "é" * 43}):
        r = await c.get("/api/config", headers=headers)
        assert r.status == 401, headers
        assert await r.json() == {"error": "unauthorized"}


async def test_key_in_query_rejected_for_http(make_client, env):
    c = await make_client(local=False)
    r = await c.get("/api/config", params={"key": env.key})
    assert r.status == 401


async def test_rate_limit(make_client, env):
    now = [1000.0]
    env.server.limiter = security.RateLimiter(max_failures=3, window=300, block=900, clock=lambda: now[0])
    c = await make_client(local=False)
    for _ in range(3):
        assert (await c.get("/api/config", headers={"X-PD-Key": "bad"})).status == 401
    # 封鎖期間連正確金鑰也回 429
    r = await c.get("/api/config", headers=env.h())
    assert r.status == 429
    now[0] += 901
    assert (await c.get("/api/config", headers=env.h())).status == 200


async def test_cf_ip_only_trusted_on_tunnel(make_client, env):
    now = [0.0]
    env.server.limiter = security.RateLimiter(max_failures=2, clock=lambda: now[0])
    lan = await make_client(local=False, via="lan")
    # 區網：偽造 CF-Connecting-IP 不能躲過封鎖 (仍以 127.0.0.1 計)
    for i in range(2):
        await lan.get("/api/config", headers={"X-PD-Key": "bad", "CF-Connecting-IP": f"1.2.3.{i}"})
    assert (await lan.get("/api/config", headers=env.h())).status == 429
    # 通道：以 CF-Connecting-IP 為準，不同 IP 不受影響
    env.server.limiter = security.RateLimiter(max_failures=2, clock=lambda: now[0])
    tun = await make_client(local=False, via="tunnel")
    for _ in range(2):
        await tun.get("/api/config", headers={"X-PD-Key": "bad", "CF-Connecting-IP": "9.9.9.9"})
    assert (await tun.get("/api/config", headers=env.h(**{"CF-Connecting-IP": "9.9.9.9"}))).status == 429
    assert (await tun.get("/api/config", headers=env.h(**{"CF-Connecting-IP": "8.8.4.4"}))).status == 200


async def test_origin_check_post(make_client, env):
    c = await make_client(local=False)
    body = json.dumps([{"t": "ping", "ts": 1}])
    r = await c.post("/api/input", data=body, headers=env.h(**{"Origin": "http://evil.example",
                                                                "X-PD-Session": SID}))
    assert r.status == 403
    origin = f"http://{c.host}:{c.port}"
    r = await c.post("/api/input", data=body, headers=env.h(**{"Origin": origin, "X-PD-Session": SID}))
    assert r.status == 204


async def test_origin_check_websocket(make_client, env):
    c = await make_client(local=True)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await c.ws_connect("/api/phone/ws", params={"role": "viewer", "key": env.key},
                           headers={"Origin": "http://evil.example"})
    assert ei.value.status == 403
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await c.ws_connect("/api/phone/ws", params={"role": "viewer", "key": "bad"})
    assert ei.value.status == 401


async def test_local_rejects_foreign_host(make_client, env):
    c = await make_client(local=True)
    r = await c.get("/api/admin/status", headers=env.h(Host="evil.example"))
    assert r.status == 403


async def test_bad_json_is_400_not_500(make_client, env):
    c = await make_client(local=True)
    for path in ("/api/input", "/api/monitor", "/api/quality", "/api/clipboard", "/api/offer",
                 "/api/admin/settings", "/api/admin/kick", "/api/admin/action"):
        r = await c.post(path, data=b"{not json", headers=env.h(**{"X-PD-Session": SID}))
        assert r.status == 400, path
        r = await c.post(path, data=b"\xff\xfe\x00", headers=env.h(**{"X-PD-Session": SID}))
        assert r.status == 400, path


# ---------------------------------------------------------------- remote API

async def test_config_shape(make_client, env):
    c = await make_client(local=False)
    r = await c.get("/api/config", headers=env.h())
    data = await r.json()
    assert set(data) == {"name", "version", "control", "monitors", "monitor", "quality", "qualities", "iceServers", "audio"}
    assert data["audio"] is False          # 測試的 Server 沒有 AudioHub
    assert data["version"] == __version__
    assert data["control"] is True
    assert [m["index"] for m in data["monitors"]] == [1, 2]
    assert data["qualities"] == {"smooth": "省流量", "balanced": "流暢", "sharp": "清晰"}
    assert data["iceServers"][0]["urls"]


async def test_input_forwarded_and_view_only(make_client, env):
    c = await make_client(local=False)
    evs = [{"t": "move", "x": 0.5, "y": 0.5}, {"t": "ping", "ts": 1}, {"t": "info", "mode": "通道備援"},
           {"t": "click"}]
    r = await c.post("/api/input", json=evs, headers=env.h(**{"X-PD-Session": SID}))
    assert r.status == 204
    assert env.controller.events == [evs[0], evs[3]]
    assert env.server.sessions[SID].route == "通道備援"
    assert env.server.sessions[SID].kind == "fallback"
    env.store.update(allow_control=False)
    env.controller.events.clear()
    r = await c.post("/api/input", json=[{"t": "click"}, {"t": "info", "mode": "x"}],
                     headers=env.h(**{"X-PD-Session": SID}))
    assert r.status == 204
    assert env.controller.events == []
    assert env.server.sessions[SID].route == "x"


async def test_input_limits_and_session_required(make_client, env):
    c = await make_client(local=False)
    r = await c.post("/api/input", json=[{"t": "click"}], headers=env.h())
    assert r.status == 400
    r = await c.post("/api/input", json=[{"t": "click"}], headers=env.h(**{"X-PD-Session": "bad id!"}))
    assert r.status == 400
    r = await c.post("/api/input", json=[{"t": "click"}] * 500 + ["junk", 5, None],
                     headers=env.h(**{"X-PD-Session": SID}))
    assert r.status == 204
    assert len(env.controller.events) == srv.MAX_EVENTS


async def test_fallback_session_cap(make_client, env, monkeypatch):
    monkeypatch.setattr(srv, "MAX_FALLBACK", 2)
    c = await make_client(local=False)
    for i in range(2):
        r = await c.post("/api/input", json=[], headers=env.h(**{"X-PD-Session": f"session-{i:04d}"}))
        assert r.status == 204
    r = await c.post("/api/input", json=[], headers=env.h(**{"X-PD-Session": "session-9999"}))
    assert r.status == 503


async def test_frame(make_client, env):
    env.server.frame_timeout = 0.3
    c = await make_client(local=False)
    h = env.h(**{"X-PD-Session": SID})
    # 還沒有畫面 → 逾時 204
    r = await c.get("/api/frame", headers=h)
    assert r.status == 204
    env.grabber.push()
    r = await c.get("/api/frame", params={"last": "-1", "q": "70", "w": "800"}, headers=h)
    assert r.status == 200 and r.content_type == "image/jpeg"
    assert r.headers["X-Frame-Id"] == "1"
    assert (await r.read()).startswith(b"\xff\xd8")
    assert env.grabber.calls[-1] == ("jpeg", 70, 800)
    assert env.grabber.demands > 0
    # 同一張 → 等到逾時 204
    r = await c.get("/api/frame", params={"last": "1"}, headers=h)
    assert r.status == 204
    assert SID in env.server.sessions
    # 畫質範圍會被夾住；格式錯 → 400
    await c.get("/api/frame", params={"last": "0", "q": "5", "w": "99999"}, headers=h)
    assert env.grabber.calls[-1] == ("jpeg", 20, 4000)
    r = await c.get("/api/frame", params={"q": "abc"}, headers=h)
    assert r.status == 400


async def test_frame_wakes_on_new_frame(make_client, env):
    env.server.frame_timeout = 5
    c = await make_client(local=False)
    env.grabber.push()
    h = env.h(**{"X-PD-Session": SID})
    assert env.grabber.on_new_frame is not None      # server 啟動時自動接上

    async def later():
        await asyncio.sleep(0.15)
        env.grabber.push()

    t0 = time.monotonic()
    task = asyncio.ensure_future(later())
    r = await c.get("/api/frame", params={"last": "1"}, headers=h)
    await task
    assert r.status == 200 and r.headers["X-Frame-Id"] == "2"
    assert time.monotonic() - t0 < 2


async def test_clipboard(make_client, env):
    c = await make_client(local=False)
    r = await c.get("/api/clipboard", headers=env.h())
    assert await r.json() == {"text": "hello 剪貼簿"}
    r = await c.post("/api/clipboard", json={"text": "新內容 🎉"}, headers=env.h())
    assert r.status == 204
    assert env.clipboard["text"] == "新內容 🎉"
    r = await c.post("/api/clipboard", json={"text": "a" * (srv.CLIPBOARD_MAX + 1)}, headers=env.h())
    assert r.status == 413
    r = await c.post("/api/clipboard", json={"text": 5}, headers=env.h())
    assert r.status == 400
    r = await c.post("/api/clipboard", data=b"x" * (3 * 1024 * 1024), headers=env.h())
    assert r.status == 413
    env.store.update(allow_control=False)
    r = await c.post("/api/clipboard", json={"text": "x"}, headers=env.h())
    assert r.status == 403
    # 只能看：也不能讀電腦剪貼簿
    r = await c.get("/api/clipboard", headers=env.h())
    assert r.status == 403 and await r.json() == {"error": "view_only"}


def test_sanitize_filename():
    assert sanitize_filename("../../evil<>.txt") == "evil.txt"
    assert sanitize_filename("C:\\Windows\\system32\\a|b?.exe") == "ab.exe"
    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename("con.txt") == "_con.txt"
    assert sanitize_filename("LPT9.log") == "_LPT9.log"
    assert sanitize_filename("COM10.txt") == "COM10.txt"
    assert sanitize_filename("  ..hidden. ") == "hidden"
    assert sanitize_filename("a\x00b\x1fc\x7f.txt") == "abc.txt"
    assert sanitize_filename("") == "file"
    assert sanitize_filename(None) == "file"
    assert sanitize_filename("...") == "file"
    long = sanitize_filename("中" * 300 + ".pdf")
    assert len(long) <= 150 and long.endswith(".pdf")
    assert sanitize_filename("報告 v2.docx") == "報告 v2.docx"
    # 雙向覆寫/零寬/換行等格式字元會偽裝副檔名，一律去掉
    assert sanitize_filename("invoice\u202efdp.exe") == "invoicefdp.exe"
    assert sanitize_filename("a\u200bb\u2028c\u2066.txt") == "abc.txt"


async def _upload(c, env, name, data=b"hello"):
    # 照瀏覽器的格式手動組 multipart (aiohttp 的 FormData 會把檔名 percent-encode)
    b = "----pdtestboundary"
    head = (f'--{b}\r\nContent-Disposition: form-data; name="note"\r\n\r\nignored\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n')
    body = head.encode("utf-8") + data + f"\r\n--{b}--\r\n".encode()
    return await c.post("/api/upload", data=body,
                        headers=env.h(**{"Content-Type": f"multipart/form-data; boundary={b}"}))


async def test_upload(make_client, env, pd_home):
    c = await make_client(local=False)
    r = await _upload(c, env, "../evil<>.txt", b"one")
    assert r.status == 200
    assert await r.json() == {"saved": "evil.txt"}
    r = await _upload(c, env, "evil.txt", b"two")
    assert (await r.json())["saved"] == "evil (1).txt"
    r = await _upload(c, env, "evil.txt", b"three")
    assert (await r.json())["saved"] == "evil (2).txt"
    r = await _upload(c, env, "NUL.txt", b"x")
    assert (await r.json())["saved"] == "_NUL.txt"
    d = pd_home / "downloads"
    assert (d / "evil.txt").read_bytes() == b"one"
    assert (d / "evil (1).txt").read_bytes() == b"two"
    assert not list(d.glob("*.part"))
    assert ("收到檔案", "evil.txt") in env.events


async def test_upload_errors(make_client, env, monkeypatch, pd_home):
    c = await make_client(local=False)
    form = aiohttp.FormData()
    form.add_field("other", b"x", filename="a.txt")
    r = await c.post("/api/upload", data=form, headers=env.h())
    assert r.status == 400
    r = await c.post("/api/upload", data=b"plain", headers=env.h())
    assert r.status == 400
    monkeypatch.setattr(srv, "UPLOAD_MAX", 1000)
    r = await _upload(c, env, "big.bin", b"x" * 300_000)
    assert r.status == 413
    assert not list((pd_home / "downloads").glob("*"))
    env.store.update(allow_control=False)
    r = await _upload(c, env, "a.txt")
    assert r.status == 403


async def test_monitor_and_quality(make_client, env):
    c = await make_client(local=False)
    r = await c.post("/api/monitor", json={"index": 2}, headers=env.h())
    assert r.status == 204 and env.store.settings.monitor == 2
    for bad in ({"index": 5}, {"index": "1"}, {"index": True}, {}):
        assert (await c.post("/api/monitor", json=bad, headers=env.h())).status == 400, bad
    r = await c.post("/api/quality", json={"preset": "sharp"}, headers=env.h())
    assert r.status == 204 and env.store.settings.quality == "sharp"
    for bad in ({"preset": "ultra"}, {"preset": 1}, {}):
        assert (await c.post("/api/quality", json=bad, headers=env.h())).status == 400, bad
    r = await c.post("/api/quality", json=["sharp"], headers=env.h())
    assert r.status == 400


async def test_offer_datachannel(make_client, env):
    c = await make_client(local=False)
    r = await c.post("/api/offer", json={"sdp": "v=0", "type": "offer", "device": "Pixel 8"}, headers=env.h())
    assert r.status == 200
    data = await r.json()
    assert data["sdp"] == "answer-sdp" and data["type"] == "answer"
    sid = data["session"]
    sess = env.server.sessions[sid]
    assert sess.kind == "webrtc" and sess.device == "Pixel 8" and sess.ip == "127.0.0.1"
    pc = env.pcs[-1]
    ch = FakeChannel()
    await pc.emit("datachannel", ch)
    await ch.emit("message", json.dumps([{"t": "ping", "ts": 123}]))
    assert json.loads(ch.sent[-1]) == {"t": "pong", "ts": 123}
    await ch.emit("message", json.dumps([{"t": "cursor"}]))          # v2.5：放大時跟著游標
    assert json.loads(ch.sent[-1]) == {"t": "cursor", "x": 0.25, "y": 0.75}
    n = len(ch.sent)
    env.controller.cursor_pos = None                                 # 游標在別的螢幕：不回
    await ch.emit("message", json.dumps([{"t": "cursor"}]))
    env.controller.cursor_pos = (0.25, 0.75)
    env.store.update(allow_control=False)                             # 只能看：不回
    await ch.emit("message", json.dumps([{"t": "cursor"}]))
    env.store.update(allow_control=True)
    assert len(ch.sent) == n
    await ch.emit("message", json.dumps({"t": "info", "mode": "區網 P2P 直連"}))
    assert sess.route == "區網 P2P 直連"
    await ch.emit("message", json.dumps([{"t": "click"}]))
    await ch.emit("message", "not json")
    await ch.emit("message", b"\x00binary")
    assert env.controller.events == [{"t": "click"}]
    await pc.set_state("connected")
    assert env.events[-1][0] == "裝置已連線" and "Pixel 8" in env.events[-1][1]
    released = env.controller.released
    await pc.set_state("failed")
    assert sid not in env.server.sessions
    assert env.controller.released > released
    assert pc.closed


async def test_pong_reports_input_block(make_client, env):
    """v2.5.1：UAC / 鎖定畫面、系統管理員視窗 → 告訴觀看端為什麼不能操控。"""
    c = await make_client(local=False)
    await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())
    ch = FakeChannel()
    await env.pcs[-1].emit("datachannel", ch)

    async def ping():
        await ch.emit("message", json.dumps([{"t": "ping", "ts": 1}]))
        return json.loads(ch.sent[-1]).get("blk")
    assert await ping() is None
    for kind in ("secure", "elevated"):
        env.controller.block = kind
        assert await ping() == kind
    env.store.update(allow_control=False)
    assert await ping() is None                     # 本來就只能看：不用提示系統管理員視窗
    env.controller.block = "secure"
    assert await ping() == "secure"                 # 但畫面會停住，還是要說


async def test_refresh_requests_keyframe(make_client, env, monkeypatch):
    calls = []
    monkeypatch.setattr(srv.webrtc, "request_keyframe", calls.append, raising=False)
    c = await make_client(local=False)
    await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())
    ch = FakeChannel()
    await env.pcs[-1].emit("datachannel", ch)
    for _ in range(3):                              # 太密集只算一次
        await ch.emit("message", json.dumps([{"t": "refresh"}]))
    assert calls == [env.pcs[-1]] and env.controller.events == []


async def test_reconnect_drops_replaced_session(env, make_client):
    """同一支手機 (cid) 重新連上：舊連線馬上關掉；別人的不動。"""
    await make_client(local=False)
    s = env.server
    ids = [(await s.handle_offer("v=0", "p", cid=cid))["session"] for cid in ("aa", "bb", "aa")]
    old, other, new = env.pcs[-3:]
    await old.set_state("connected")
    await other.set_state("connected")
    assert len(s.sessions) == 3
    await new.set_state("connected")
    assert ids[0] not in s.sessions and old.closed
    assert ids[1] in s.sessions and ids[2] in s.sessions


async def test_offer_errors(make_client, env, monkeypatch):
    c = await make_client(local=False)
    for bad in ({"sdp": "v=0", "type": "answer"}, {"type": "offer"}, {"sdp": "bad", "type": "offer"}, []):
        r = await c.post("/api/offer", json=bad, headers=env.h())
        assert r.status == 400, bad
    monkeypatch.setattr(srv, "MAX_WEBRTC", 1)
    assert (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())).status == 200
    assert (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())).status == 503


async def test_viewer_ws_only_on_local(make_client, env):
    remote = await make_client(local=False)
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await remote.ws_connect("/api/phone/ws", params={"role": "viewer", "key": env.key})
    assert ei.value.status == 403
    local = await make_client(local=True)
    ws = await local.ws_connect("/api/phone/ws", params={"role": "viewer", "key": env.key})
    assert await ws.receive_json(timeout=2) == {"t": "phone", "online": False}
    await ws.close()


async def test_phone_ws_via_label(make_client, env):
    c = await make_client(local=False, via="tunnel")
    ws = await c.ws_connect("/api/phone/ws", params={"role": "phone", "key": env.key})
    assert await ws.receive_json(timeout=2) == {"t": "via", "via": "外網 (Cloudflare 通道)"}
    assert env.relay.info["online"] is True
    await ws.close()
    with pytest.raises(aiohttp.WSServerHandshakeError) as ei:
        await c.ws_connect("/api/phone/ws", params={"role": "nope", "key": env.key})
    assert ei.value.status == 400


async def test_phone_ws_no_compression(make_client, env):
    """v2.3：手機與觀看頁 WebSocket 都不協商 permessage-deflate (客戶端要求也不給)。"""
    c = await make_client(local=True)
    for role in ("phone", "viewer"):
        ws = await c.ws_connect("/api/phone/ws", params={"role": role, "key": env.key}, compress=15)
        assert "Sec-WebSocket-Extensions" not in ws._response.headers, role
        assert ws.compress == 0, role
        await ws.receive(timeout=2)
        await ws.close()


# ---------------------------------------------------------------- local 限定 (控制台)

async def test_admin_routes_absent_on_remote(make_client, env):
    c = await make_client(local=False, via="tunnel")
    for path in ("/admin", "/phone", "/api/admin/status", "/api/admin/qr.png"):
        assert (await c.get(path, headers=env.h())).status == 404, path
    for path in ("/api/admin/settings", "/api/admin/reset-pairing", "/api/admin/kick", "/api/admin/action"):
        assert (await c.post(path, json={}, headers=env.h())).status in (404, 405), path


async def test_admin_pages_and_status(make_client, env):
    c = await make_client(local=True)
    for path in ("/admin", "/phone"):
        r = await c.get(path)
        assert r.status == 200 and r.headers["Content-Security-Policy"] == srv.CSP
    assert (await c.get("/api/admin/status")).status == 401
    r = await c.get("/api/admin/status", headers=env.h())
    assert (await r.json())["pair_code"] == env.store.settings.pair_code
    r = await c.get("/api/admin/qr.png", headers=env.h())
    assert r.status == 200 and r.content_type == "image/png"
    assert (await r.read()).startswith(b"\x89PNG")


async def test_admin_settings(make_client, env):
    c = await make_client(local=True)
    r = await c.post("/api/admin/settings", json={"fps": 20, "show_indicator": False}, headers=env.h())
    assert r.status == 200
    assert (await r.json())["settings"]["fps"] == 20
    assert env.store.settings.fps == 20 and env.store.settings.show_indicator is False
    for bad in ({"access_key": "weak"}, {"pair_code": "AAAA"}, {"nope": 1}, {"quality": "ultra"}, {"fps": "x"}):
        r = await c.post("/api/admin/settings", json=bad, headers=env.h())
        assert r.status == 400, bad
        assert "error" in await r.json()


async def test_admin_reset_pairing(make_client, env):
    c = await make_client(local=True)
    old_key, old_code = env.key, env.store.settings.pair_code
    await c.post("/api/input", json=[], headers=env.h(**{"X-PD-Session": SID}))
    assert SID in env.server.sessions
    r = await c.post("/api/admin/reset-pairing", headers=env.h())
    assert r.status == 200
    data = await r.json()
    assert data["access_key"] == env.key != old_key
    assert data["pair_code"] != old_code
    assert env.server.sessions == {}
    assert (await c.get("/api/admin/status", headers={"X-PD-Key": old_key})).status == 401
    assert (await c.get("/api/admin/status", headers=env.h())).status == 200


async def test_kick(make_client, env):
    c = await make_client(local=True)
    h = env.h(**{"X-PD-Session": SID})
    await c.post("/api/input", json=[{"t": "info", "mode": "通道備援", "device": "iPad"}], headers=h)
    assert env.server.sessions[SID].device == "iPad"
    released = env.controller.released
    r = await c.post("/api/admin/kick", json={"id": SID}, headers=env.h())
    assert r.status == 204
    assert SID not in env.server.sessions
    assert env.controller.released > released
    r = await c.post("/api/input", json=[{"t": "click"}], headers=h)
    assert r.status == 403 and await r.json() == {"error": "kicked"}
    assert (await c.get("/api/frame", headers=h)).status == 403
    assert env.session_updates[-1] == []
    assert (await c.post("/api/admin/kick", json={"id": 5}, headers=env.h())).status == 400


async def test_kick_all_webrtc(make_client, env):
    c = await make_client(local=False)
    data = await (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())).json()
    pc = env.pcs[-1]
    ch = FakeChannel()
    await pc.emit("datachannel", ch)
    await env.server.kick(None)
    assert pc.closed
    assert json.loads(ch.sent[-1]) == {"t": "kicked"}
    assert data["session"] not in env.server.sessions
    r = await c.get("/api/config", headers=env.h(**{"X-PD-Session": data["session"]}))
    assert r.status == 403


async def test_admin_action(make_client, env, monkeypatch):
    c = await make_client(local=True)
    r = await c.post("/api/admin/action", json={"name": "open_logs"}, headers=env.h())
    assert r.status == 204 and env.actions == ["open_logs"]
    for bad in ({"name": "rm -rf"}, {"name": "create_shortcut"}, {}):   # 沒提供的動作 → 400
        assert (await c.post("/api/admin/action", json=bad, headers=env.h())).status == 400, bad
    r = await c.post("/api/admin/action", json={"name": "quit"}, headers=env.h())
    assert r.status == 204
    for _ in range(40):
        if "quit" in env.actions:
            break
        await asyncio.sleep(0.05)
    assert "quit" in env.actions


async def test_sweep_removes_stale_fallback(make_client, env):
    c = await make_client(local=False)
    await c.post("/api/input", json=[], headers=env.h(**{"X-PD-Session": SID}))
    env.server.sessions[SID].last_seen -= srv.SESSION_TIMEOUT + 1
    released = env.controller.released
    await env.server._sweep()
    assert SID not in env.server.sessions
    assert env.controller.released > released


async def test_fallback_connect_notification(make_client, env, monkeypatch):
    c = await make_client(local=False)
    h = env.h(**{"X-PD-Session": SID})
    await c.post("/api/input", json=[{"t": "info", "mode": "通道備援", "device": "Galaxy"}], headers=h)
    assert env.events == [("裝置已連線", "Galaxy（127.0.0.1）")]
    await c.post("/api/input", json=[{"t": "info", "mode": "通道備援"}], headers=h)
    assert len(env.events) == 1      # 同一個 session 只通知一次
    env.store.update(notify_on_connect=False)
    await c.post("/api/input", json=[{"t": "info"}], headers=env.h(**{"X-PD-Session": "other-session"}))
    assert len(env.events) == 1


# ---------------------------------------------------------------- 審查修正

async def test_local_cross_site_does_not_lock_out_console(make_client, env):
    # 網頁可對 127.0.0.1 發 no-cors GET：跨站請求要先拒絕且不計失敗
    c = await make_client(local=True)
    for _ in range(15):
        r = await c.get("/api/config", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status == 403
        r = await c.get("/api/config", headers={"Origin": "http://evil.example"})
        assert r.status == 403
    assert (await c.get("/api/admin/status", headers=env.h())).status == 200


async def test_local_valid_key_bypasses_block(make_client, env):
    now = [0.0]
    env.server.limiter = security.RateLimiter(max_failures=3, clock=lambda: now[0])
    local = await make_client(local=True)
    lan = await make_client(local=False)
    for _ in range(3):
        assert (await local.get("/api/config", headers={"X-PD-Key": "bad"})).status == 401
    # 127.0.0.1 已被封鎖：錯誤金鑰回 429，但本機控制台帶正確金鑰仍可用
    assert (await local.get("/api/config", headers={"X-PD-Key": "bad"})).status == 429
    assert (await local.get("/api/admin/status", headers=env.h())).status == 200
    # 遠端 listener 照舊：封鎖期間正確金鑰也是 429
    assert (await lan.get("/api/config", headers=env.h())).status == 429


async def test_session_end_releases_only_its_input(make_client, env):
    c = await make_client(local=False)
    a, b = env.h(**{"X-PD-Session": "sess-aaaaaaaa"}), env.h(**{"X-PD-Session": "sess-bbbbbbbb"})
    await c.post("/api/input", json=[{"t": "down"}], headers=a)
    await c.post("/api/input", json=[], headers=b)
    assert env.controller.owners[-1] == "sess-aaaaaaaa"
    await env.server.kick("sess-bbbbbbbb")
    assert env.controller.release_owners[-1] == "sess-bbbbbbbb"   # 只放開 B 的，A 繼續拖曳
    await env.server.kick("sess-aaaaaaaa")
    assert env.controller.release_owners[-1] is None              # 最後一個斷線：全部放開


async def test_offer_cap_counts_pending(make_client, env, monkeypatch):
    from pocketdesk import webrtc
    gate = asyncio.Event()

    async def slow_answer(offer, track, ice, audio_track=None):
        await gate.wait()
        from conftest import FakePC
        return FakePC(), {"sdp": "answer-sdp", "type": "answer"}

    monkeypatch.setattr(webrtc, "answer", slow_answer)
    monkeypatch.setattr(srv, "MAX_WEBRTC", 2)
    c = await make_client(local=False)
    body = {"sdp": "v=0", "type": "offer"}
    tasks = [asyncio.ensure_future(c.post("/api/offer", json=body, headers=env.h())) for _ in range(4)]
    await asyncio.sleep(0.2)
    gate.set()
    statuses = sorted([(await t).status for t in tasks])
    assert statuses == [200, 200, 503, 503]
    assert env.server._pending_offers == 0
    assert sum(1 for s in env.server.sessions.values() if s.kind == "webrtc") == 2


async def test_device_name_cleaned(make_client, env):
    c = await make_client(local=False)
    h = env.h(**{"X-PD-Session": SID})
    await c.post("/api/input", json=[{"t": "info", "mode": "x", "device": "Pix\u202eel\n8\u200b"}], headers=h)
    assert env.server.sessions[SID].device == "Pixel8"


async def test_upload_notification_follows_toggle(make_client, env, pd_home):
    c = await make_client(local=False)
    env.store.update(notify_on_connect=False)
    r = await _upload(c, env, "quiet.txt", b"x")
    assert r.status == 200
    assert not any(t == "收到檔案" for t, _ in env.events)


# ---------------------------------------------------------------- v2.1：資料通道 RPC / 傳檔 / TURN

async def _until(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("逾時")
        await asyncio.sleep(0.01)


async def _webrtc_session(c, env, label="input"):
    data = await (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer", "device": "Pixel"},
                               headers=env.h())).json()
    ch = FakeChannel(label)
    await env.pcs[-1].emit("datachannel", ch)
    return env.server.sessions[data["session"]], ch


def _find_rpc(ch, rid):
    for x in ch.sent:
        d = json.loads(x)
        if d.get("t") == "rpc" and d.get("id") == rid:
            return d
    return None


async def _rpc(ch, rid, m, a=None):
    msg = {"t": "rpc", "id": rid, "m": m}
    if a is not None:
        msg["a"] = a
    await ch.emit("message", json.dumps(msg))
    await _until(lambda: _find_rpc(ch, rid) is not None)
    return _find_rpc(ch, rid)


def _replies(ch):
    return [d for d in (json.loads(x) for x in ch.sent) if d.get("t") != "enc"]


async def test_input_channel_sends_encoder_first(make_client, env, monkeypatch):
    from pocketdesk import webrtc
    monkeypatch.setattr(webrtc, "encoder_name", lambda: "h264_nvenc", raising=False)
    c = await make_client(local=False)
    _, ch = await _webrtc_session(c, env)
    assert json.loads(ch.sent[0]) == {"t": "enc", "name": "h264_nvenc"}


async def test_rpc_methods(make_client, env):
    c = await make_client(local=False)
    sess, ch = await _webrtc_session(c, env)
    r = await _rpc(ch, 1, "config")
    assert r["ok"] is True and r["r"] == await (await c.get("/api/config", headers=env.h())).json()
    assert (await _rpc(ch, 2, "clipboard.get")) == {"t": "rpc", "id": 2, "ok": True, "r": {"text": "hello 剪貼簿"}}
    assert (await _rpc(ch, 3, "clipboard.set", {"text": "來自手機"}))["ok"] is True
    assert env.clipboard["text"] == "來自手機"
    assert (await _rpc(ch, 4, "monitor", {"index": 2}))["ok"] is True and env.store.settings.monitor == 2
    assert (await _rpc(ch, 5, "quality", {"preset": "sharp"}))["ok"] is True
    assert env.store.settings.quality == "sharp"
    for rid, m, a in ((6, "monitor", {"index": 9}), (7, "monitor", {"index": True}), (8, "quality", {"preset": "x"}),
                      (9, "clipboard.set", {"text": 5}), (10, "nope", None), (11, "monitor", "bad"),
                      (12, "clipboard.set", {"text": "x" * (srv.CLIPBOARD_MAX + 1)})):
        r = await _rpc(ch, rid, m, a)
        assert r == {"t": "rpc", "id": rid, "ok": False, "e": "bad"}, m
    # id 不是整數：無法回覆，直接忽略；RPC 也不會當成輸入事件送給 controller
    await ch.emit("message", json.dumps({"t": "rpc", "id": "x", "m": "config"}))
    await ch.emit("message", json.dumps([{"t": "rpc", "id": 99, "m": "clipboard.get"}, {"t": "click"}]))
    await _until(lambda: _find_rpc(ch, 99) is not None)
    assert env.controller.events == [{"t": "click"}]
    assert sess.channel is ch


async def test_rpc_view_only_and_errors(make_client, env, monkeypatch):
    from pocketdesk import winput
    c = await make_client(local=False)
    _, ch = await _webrtc_session(c, env)
    env.store.update(allow_control=False)
    for rid, m in ((1, "clipboard.get"), (2, "clipboard.set")):
        r = await _rpc(ch, rid, m, {"text": "x"})
        assert r == {"t": "rpc", "id": rid, "ok": False, "e": "view_only"}
    assert env.clipboard["text"] == "hello 剪貼簿"
    assert (await _rpc(ch, 3, "config"))["r"]["control"] is False
    env.store.update(allow_control=True)

    def busy():
        raise OSError("busy")
    monkeypatch.setattr(winput, "get_clipboard_text", busy)
    assert (await _rpc(ch, 4, "clipboard.get"))["e"] == "error"
    # 回覆太大 (超過瀏覽器 SCTP 訊息上限) → error，不送出巨大訊息
    monkeypatch.setattr(winput, "get_clipboard_text", lambda: "字" * 200_000)
    assert (await _rpc(ch, 5, "clipboard.get"))["e"] == "error"


async def test_rpc_large_clipboard_set_accepted(make_client, env):
    c = await make_client(local=False)
    _, ch = await _webrtc_session(c, env)
    text = "a" * (srv.MAX_DC_MESSAGE + 10)              # 超過一般輸入訊息上限，RPC 仍可
    assert (await _rpc(ch, 1, "clipboard.set", {"text": text}))["ok"] is True
    assert env.clipboard["text"] == text
    # 一般輸入事件仍受 64KB 限制
    await ch.emit("message", json.dumps([{"t": "click", "pad": "x" * srv.MAX_DC_MESSAGE}]))
    assert env.controller.events == []


async def test_file_channel_upload(make_client, env, pd_home):
    c = await make_client(local=False)
    sess, ch = await _webrtc_session(c, env, "file")
    assert sess.channel is None                          # file 通道不取代 input 通道
    assert ch.sent == []                                 # enc 只走 input 通道
    data = bytes(range(256)) * 200                       # 51200 bytes，分 16KB 片段
    await ch.emit("message", json.dumps({"name": "../報告<1>.pdf", "size": len(data)}))
    for i in range(0, len(data), 16384):
        await ch.emit("message", data[i:i + 16384])
    await ch.emit("message", json.dumps({"done": True}))
    await _until(lambda: _replies(ch))
    assert _replies(ch) == [{"saved": "報告1.pdf"}]
    d = pd_home / "downloads"
    assert (d / "報告1.pdf").read_bytes() == data
    assert ("收到檔案", "報告1.pdf") in env.events
    # 同一個通道接著傳第二個 (同名 → 自動改名)，空檔也可以
    await ch.emit("message", json.dumps({"name": "報告1.pdf", "size": 0}))
    await ch.emit("message", json.dumps({"done": True}))
    await _until(lambda: len(_replies(ch)) == 2)
    assert _replies(ch)[1] == {"saved": "報告1 (1).pdf"}
    assert not list(d.glob("*.part"))


async def test_file_channel_errors(make_client, env, pd_home, monkeypatch):
    c = await make_client(local=False)
    _, ch = await _webrtc_session(c, env, "file")
    d = pd_home / "downloads"

    async def expect(n, err):
        await _until(lambda: len(_replies(ch)) >= n)
        assert _replies(ch)[n - 1] == {"error": err}

    # 實際大小與宣告不符
    await ch.emit("message", json.dumps({"name": "a.bin", "size": 10}))
    await ch.emit("message", b"12345")
    await ch.emit("message", json.dumps({"done": True}))
    await expect(1, "bad")
    # 超過宣告大小
    await ch.emit("message", json.dumps({"name": "a.bin", "size": 3}))
    await ch.emit("message", b"12345")
    await expect(2, "too_large")
    await ch.emit("message", json.dumps({"done": True}))          # 已作廢：忽略
    # 宣告超過上限
    monkeypatch.setattr(srv, "UPLOAD_MAX", 100)
    await ch.emit("message", json.dumps({"name": "big.bin", "size": 101}))
    await expect(3, "too_large")
    for bad in ({"name": "x", "size": -1}, {"name": "x", "size": "5"}, {"name": "x"}):
        await ch.emit("message", json.dumps(bad))
    await expect(6, "bad")
    await ch.emit("message", "not json")
    await expect(7, "bad")
    await ch.emit("message", b"x" * (srv.MAX_FILE_CHUNK + 1))     # 沒有進行中的檔案：忽略
    # 只能看：拒絕
    env.store.update(allow_control=False)
    await ch.emit("message", json.dumps({"name": "a.bin", "size": 1}))
    await expect(8, "view_only")
    env.store.update(allow_control=True)
    # 傳到一半換下一個檔案 / 通道關閉：暫存檔要清掉
    await ch.emit("message", json.dumps({"name": "half.bin", "size": 50}))
    await ch.emit("message", b"x" * 10)
    await _until(lambda: d.exists() and list(d.glob("*.part")))
    await ch.emit("message", json.dumps({"name": "next.bin", "size": 50}))
    await ch.emit("message", b"y" * 5)
    await ch.emit("close")
    await _until(lambda: not list(d.glob("*.part")))
    assert list(d.iterdir()) == []
    assert not any(t == "收到檔案" for t, _ in env.events)


async def test_handle_offer_direct(make_client, env, monkeypatch):
    await make_client(local=False)
    res = await env.server.handle_offer("v=0", "Phone\n1", ip="mqtt", via="mqtt", cid="a" * 16)
    assert res["type"] == "answer" and res["sdp"] == "answer-sdp"
    sess = env.server.sessions[res["session"]]
    assert (sess.via, sess.ip, sess.cid, sess.device) == ("mqtt", "mqtt", "a" * 16, "Phone1")
    for bad in ("", None, "bad sdp"):
        with pytest.raises(srv.OfferError) as ei:
            await env.server.handle_offer(bad, "", ip="mqtt", via="mqtt")
        assert ei.value.code == "bad"
    monkeypatch.setattr(srv, "MAX_WEBRTC", 1)
    with pytest.raises(srv.OfferError) as ei:
        await env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt")
    assert ei.value.code == "too_many"
    assert env.server._pending_offers == 0


async def test_effective_fps_used_for_track(make_client, env, monkeypatch):
    from pocketdesk import webrtc
    tracks = []
    monkeypatch.setattr(webrtc, "ScreenTrack", lambda g, fps: tracks.append(fps) or "track")
    c = await make_client(local=False)
    assert (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())).status == 200
    fps = tracks[-1]
    env.store.update(quality="balanced", fps=0)
    assert fps() == 60                                   # 流暢 = 60fps
    env.store.update(quality="sharp")
    assert fps() == 30
    env.store.update(fps=24)
    assert fps() == 24
    assert srv.effective_fps(type("S", (), {"fps": 0, "quality": "nope"})()) == 30


async def test_extra_ice_from_host(make_client, env, monkeypatch):
    from conftest import FakePC
    from pocketdesk import webrtc
    turn = {"urls": ["turn:turn.cloudflare.com:3478?transport=udp"], "username": "u", "credential": "p"}
    env.server.get_ice = lambda: [turn]
    c = await make_client(local=False)
    data = await (await c.get("/api/config", headers=env.h())).json()
    assert data["iceServers"][0]["urls"] == webrtc.STUN_SERVERS and turn in data["iceServers"]
    ices = []

    async def fake_answer(offer, track, ice):
        ices.append(ice)
        return FakePC(), {"sdp": "a", "type": "answer"}
    monkeypatch.setattr(webrtc, "answer", fake_answer)
    assert (await c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=env.h())).status == 200
    assert turn in ices[-1]

    def broken():
        raise RuntimeError("cloudflare down")
    env.server.get_ice = broken                         # TURN 失敗不影響基本功能
    data = await (await c.get("/api/config", headers=env.h())).json()
    assert data["iceServers"] == webrtc.ice_servers(env.store.settings)


async def test_admin_turn_test(make_client, env):
    local = await make_client(local=True)
    r = await local.post("/api/admin/turn-test", headers=env.h())
    assert await r.json() == {"ok": False, "error": "not_available", "servers": 0}
    env.server.turn_test = lambda: {"ok": True, "servers": 2}
    r = await local.post("/api/admin/turn-test", headers=env.h())
    assert r.status == 200 and await r.json() == {"ok": True, "servers": 2}

    def boom():
        raise RuntimeError("x")
    env.server.turn_test = boom
    assert (await (await local.post("/api/admin/turn-test", headers=env.h())).json())["ok"] is False
    remote = await make_client(local=False)
    assert (await remote.post("/api/admin/turn-test", headers=env.h())).status == 404
    assert (await local.post("/api/admin/turn-test")).status == 401


async def test_admin_turn_test_metered(make_client, env, monkeypatch):
    """turn-test 接上真的 MeteredTurn (urllib 換成假的，不連網)：成功與 401 都不洩漏 API Key。"""
    import io
    import urllib.error
    from pocketdesk import turn
    key = "TopSecret_Key-9"
    state = {"fail": None}

    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *e):
            self.close()

    def fake(req, timeout=None, context=None):
        assert req.full_url.startswith("https://demo.metered.live/api/v1/turn/credentials?apiKey=")
        if state["fail"]:
            raise urllib.error.HTTPError(req.full_url, state["fail"], "err", {}, None)
        return R(json.dumps([{"urls": "turn:global.relay.metered.ca:80", "username": "u", "credential": "c"},
                             {"urls": "turns:global.relay.metered.ca:443?transport=tcp",
                              "username": "u", "credential": "c"}]).encode())

    monkeypatch.setattr(turn.urllib.request, "urlopen", fake)
    env.server.turn_test = turn.MeteredTurn("demo", key).test
    local = await make_client(local=True)
    r = await local.post("/api/admin/turn-test", headers=env.h())
    assert r.status == 200 and await r.json() == {"ok": True, "servers": 1}
    state["fail"] = 403
    body = await (await local.post("/api/admin/turn-test", headers=env.h())).text()
    data = json.loads(body)
    assert data["ok"] is False and "403" in data["error"] and key not in body and "metered.live" not in body


async def test_kicked_cid_blocked_on_http_offer_path(make_client, env):
    await make_client(local=False)
    res = await env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt", cid="b" * 16)
    await env.server.kick(res["session"])
    with pytest.raises(srv.OfferError) as ei:
        await env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt", cid="b" * 16)
    assert ei.value.code == "busy"
    # 其他 cid 不受影響
    assert (await env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt", cid="c" * 16))["type"] == "answer"


async def test_kick_all_covers_offer_in_negotiation(make_client, env, monkeypatch):
    """kick(None) 時還在協商的 offer：完成後不能變成 session (重設配對要撤銷所有裝置)。"""
    from pocketdesk import webrtc
    from conftest import FakePC
    await make_client(local=False)
    gate = asyncio.Event()
    pcs = []

    async def slow_answer(offer, track, ice, audio_track=None):
        pc = FakePC()
        pcs.append(pc)
        await gate.wait()
        return pc, {"sdp": "answer-sdp", "type": "answer"}

    monkeypatch.setattr(webrtc, "answer", slow_answer)
    task = asyncio.ensure_future(env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt", cid="d" * 16))
    while not pcs:
        await asyncio.sleep(0)
    await env.server.kick(None)
    gate.set()
    with pytest.raises(srv.OfferError) as ei:
        await task
    assert ei.value.code == "busy" and pcs[0].closed
    assert env.server.sessions == {} and env.server._pending_offers == 0
    # 之後的新 offer 照常可以建立
    assert (await env.server.handle_offer("v=0", "", ip="mqtt", via="mqtt", cid="e" * 16))["type"] == "answer"


# ---------------------------------------------------------------- 2.2：為何沒走直連 / 串流路由

async def test_info_why_stored_as_note(make_client, env, caplog):
    c = await make_client(local=True)
    h = env.h(**{"X-PD-Session": SID})
    with caplog.at_level("INFO", logger="pocketdesk.server"):
        await c.post("/api/input", json=[{"t": "info", "mode": "通道備援", "device": "iPhone",
                                         "why": "offer_error\u200b\n"}], headers=h)
    sess = env.server.sessions[SID]
    assert sess.note == "offer_error"                                   # 去掉控制字元
    assert any("未走 WebRTC" in r.getMessage() and "iPhone" in r.getMessage() for r in caplog.records)
    st = await (await c.get("/api/admin/status", headers=env.h())).json()
    assert st["sessions"][0]["note"] == sess.note and env.session_updates[-1][0]["note"] == sess.note
    await c.post("/api/input", json=[{"t": "info", "why": 5}], headers=h)     # 型別不對：不變
    assert env.server.sessions[SID].note == sess.note
    n = len(caplog.records)
    with caplog.at_level("INFO", logger="pocketdesk.server"):
        await c.post("/api/input", json=[{"t": "info", "why": w} for w in
                                         ("constructor", "a", "b", "offer_error" + "x" * 5)], headers=h)
    assert env.server.sessions[SID].note == "offer_error"                # 不在白名單：忽略、不寫日誌
    assert not any("未走 WebRTC" in r.getMessage() for r in caplog.records[n:])
    await c.post("/api/input", json=[{"t": "info", "why": "ice_timeout"}], headers=h)
    assert env.server.sessions[SID].note == "ice_timeout"


async def test_session_note_default_empty(make_client, env):
    c = await make_client(local=False)
    await c.post("/api/input", json=[{"t": "info", "mode": "通道備援"}], headers=env.h(**{"X-PD-Session": SID}))
    assert env.server.sessions[SID].to_dict()["note"] == ""


async def test_stream_route_registered_everywhere(env):
    for app in (env.server.local_app(), env.server.remote_app(via="lan"), env.server.remote_app(via="tunnel")):
        assert any(getattr(r.resource, "canonical", "") == "/api/stream/ws" for r in app.router.routes())
