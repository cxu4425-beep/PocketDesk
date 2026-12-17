"""turn：Cloudflare / Open Relay (Metered) TURN 憑證取得/快取/更新/過濾；urllib 全部用假的，不連網。"""
import io
import json
import threading
import urllib.error

import pytest

from pocketdesk import turn

CF_RESPONSE = {"iceServers": [
    {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:53"]},
    {"urls": ["turn:turn.cloudflare.com:3478?transport=udp",
              "turn:turn.cloudflare.com:53?transport=udp",
              "turn:turn.cloudflare.com:3478?transport=tcp",
              "turn:turn.cloudflare.com:80?transport=tcp",
              "turns:turn.cloudflare.com:5349?transport=tcp",
              "turns:turn.cloudflare.com:443?transport=tcp"],
     "username": "user1", "credential": "cred1"},
]}


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeNet:
    """取代 urllib.request.urlopen；記錄請求，依序回傳設定的結果。"""

    def __init__(self, monkeypatch):
        self.calls = []
        self.results = []
        self.default = CF_RESPONSE
        monkeypatch.setattr(turn.urllib.request, "urlopen", self)

    def __call__(self, req, timeout=None, context=None):
        self.calls.append({"url": req.full_url, "method": req.get_method(),
                           "auth": req.get_header("Authorization"),
                           "body": json.loads(req.data) if req.data else None,
                           "timeout": timeout, "context": context})
        r = self.results.pop(0) if self.results else self.default
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, bytes):
            return Resp(r)
        return Resp(json.dumps(r).encode())


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def net(monkeypatch):
    return FakeNet(monkeypatch)


def _http(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, None)


def test_fetch_request_and_filter(net):
    clk = Clock()
    t = turn.CloudflareTurn("abc123", "SECRET-TOKEN", ttl=86400, clock=clk)
    ice = t.get_ice()
    c = net.calls[0]
    assert c["url"] == "https://rtc.live.cloudflare.com/v1/turn/keys/abc123/credentials/generate-ice-servers"
    assert c["method"] == "POST" and c["auth"] == "Bearer SECRET-TOKEN" and c["body"] == {"ttl": 86400}
    assert c["timeout"] and c["context"] is not None
    urls = [u for s in ice for u in s["urls"]]
    assert not any(":53?" in u or u.endswith(":53") for u in urls)      # 53 埠被濾掉
    assert "turns:turn.cloudflare.com:5349?transport=tcp" in urls       # 5349 不能誤刪
    assert ice[1]["username"] == "user1" and ice[1]["credential"] == "cred1"
    st = t.status()
    assert st == {"configured": True, "ok": True, "error": None, "expires": int(clk.t + 86400)}
    assert "SECRET" not in repr(t)


def test_cache_and_refresh_window(net):
    clk = Clock()
    t = turn.CloudflareTurn("abc", "tok", ttl=1000, clock=clk)
    t.get_ice()
    clk.t += 700          # 還剩 30% → 用快取
    t.get_ice()
    assert len(net.calls) == 1
    clk.t += 150          # 剩 15% (< 20%) → 更新
    t.get_ice()
    assert len(net.calls) == 2
    assert t.expires == int(clk.t + 1000)


def test_failure_returns_last_good_then_empty(net):
    clk = Clock()
    t = turn.CloudflareTurn("abc", "tok", ttl=1000, clock=clk)
    good = t.get_ice()
    clk.t += 900
    net.results = [urllib.error.URLError("dns fail")]
    assert t.get_ice() == good                       # 失敗 → 上次仍有效的
    assert t.state == "error" and "dns fail" in t.error
    assert t.status()["ok"] is False
    n = len(net.calls)
    clk.t += 10
    assert t.get_ice() == good and len(net.calls) == n   # 退避期間不重打 API
    clk.t += 200                                         # 退避結束、憑證已過期 → 重試又失敗 → []
    net.results = [_http(500)]
    assert t.get_ice() == []
    assert "HTTP 500" in t.error


def test_failure_without_cache_is_empty(net):
    net.results = [_http(401)]
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    assert t.get_ice() == []
    assert "401" in t.error and "tok" not in t.error


def test_not_configured(net):
    for kid, tok in [("", "tok"), ("abc", ""), ("bad-id!", "tok"), ("a" * 129, "tok")]:
        t = turn.CloudflareTurn(kid, tok)
        assert not t.configured and t.get_ice() == []
        assert t.status()["configured"] is False
        r = t.test()
        assert r["ok"] is False and r["servers"] == 0
    assert net.calls == []


def test_test_reports(net):
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    assert t.test() == {"ok": True, "servers": 2}
    net.results = [_http(403)]
    r = t.test()
    assert r["ok"] is False and "403" in r["error"]
    net.results = [b"not json"]
    assert "格式" in t.test()["error"]
    net.results = [{"iceServers": [{"urls": ["stun:stun.cloudflare.com:3478"]}]}]
    assert "TURN" in t.test()["error"]                 # 只有 STUN 不算成功
    net.results = [b"x" * (turn.MAX_RESPONSE + 10)]
    assert t.test()["ok"] is False


def test_old_single_object_format(net):
    net.default = {"iceServers": {"urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
                                  "username": "u", "credential": "c"}}
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    assert t.get_ice() == [{"urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
                            "username": "u", "credential": "c"}]


def test_sanitize_limits():
    raw = [{"urls": [f"turn:h{i}:3478" for i in range(12)], "username": "u", "credential": "c"}] * 6
    out = turn.sanitize_ice(raw)
    assert len(out) == 4 and all(len(s["urls"]) == 8 for s in out)
    assert turn.sanitize_ice([{"urls": ["http://x", "turn:" + "a" * 600]}]) == []
    assert turn.sanitize_ice([{"urls": "stun:x:3478"}]) == [{"urls": ["stun:x:3478"]}]
    assert turn.sanitize_ice([{"urls": ["turn:x"], "username": "u" * 513}]) == []
    assert turn.sanitize_ice([{"urls": ["turn:x"], "credential": 5}]) == []
    assert turn.sanitize_ice("junk") == [] and turn.sanitize_ice([1, None]) == []


def test_returned_lists_are_copies(net):
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    a = t.get_ice()
    a[0]["urls"].append("turn:evil")
    assert "turn:evil" not in t.get_ice()[0]["urls"] and "turn:evil" not in t.peek()[0]["urls"]


def test_thread_safe_single_fetch(net):
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    out = []
    ths = [threading.Thread(target=lambda: out.append(t.get_ice())) for _ in range(8)]
    for th in ths:
        th.start()
    for th in ths:
        th.join(5)
    assert len(net.calls) == 1 and len(out) == 8 and all(o == out[0] for o in out)


def test_peek_does_not_fetch(net):
    clk = Clock()
    t = turn.CloudflareTurn("abc", "tok", ttl=1000, clock=clk)
    assert t.peek() == [] and net.calls == []
    t.get_ice()
    assert t.peek()
    clk.t += 1001
    assert t.peek() == [] and len(net.calls) == 1


def test_status_not_blocked_during_fetch(monkeypatch):
    """連網中 status()/peek() 不能等 (asyncio 執行緒會呼叫 status)。"""
    started, release = threading.Event(), threading.Event()

    def slow(req, timeout=None, context=None):
        started.set()
        release.wait(5)
        return Resp(json.dumps(CF_RESPONSE).encode())

    monkeypatch.setattr(turn.urllib.request, "urlopen", slow)
    t = turn.CloudflareTurn("abc", "tok", clock=Clock())
    th = threading.Thread(target=t.get_ice)
    th.start()
    assert started.wait(5)
    done = threading.Event()
    threading.Thread(target=lambda: (t.status(), t.peek(), done.set())).start()
    assert done.wait(1.0)                    # 不會卡在請求上
    release.set()
    th.join(5)
    assert t.status()["ok"] is True


def test_http_exception_enters_backoff(net):
    import http.client
    clk = Clock()
    t = turn.CloudflareTurn("abc", "tok", clock=clk)
    net.results = [http.client.IncompleteRead(b"x")]
    assert t.get_ice() == []
    assert t.state == "error" and t.error and "tok" not in t.error
    n = len(net.calls)
    assert t.get_ice() == [] and len(net.calls) == n      # 退避期間不重打
    net.results = [http.client.LineTooLong("header")]
    r = t.test()
    assert r["ok"] is False and r["servers"] == 0 and isinstance(r["error"], str)


# ---------------------------------------------------------------- Open Relay (Metered)

M_KEY = "SeCrEtKey_123-abc"
M_HOST = "global.relay.metered.ca"
M_CRED = {"username": "mu", "credential": "mc"}
# 實際回應：每個網址各一組
METERED_RESPONSE = [
    {"urls": "stun:stun.relay.metered.ca:80"},
    dict(M_CRED, urls=f"turn:{M_HOST}:80"),
    dict(M_CRED, urls=f"turn:{M_HOST}:80?transport=tcp"),
    dict(M_CRED, urls=f"turn:{M_HOST}:443"),
    dict(M_CRED, urls=f"turns:{M_HOST}:443?transport=tcp"),
]


@pytest.fixture
def mnet(monkeypatch):
    n = FakeNet(monkeypatch)
    n.default = METERED_RESPONSE
    return n


def test_metered_fetch_merges(mnet):
    from pocketdesk import pairing
    clk = Clock()
    t = turn.MeteredTurn("My-App", M_KEY, clock=clk)
    assert t.provider == "metered" and turn.CloudflareTurn("a", "b").provider == "cloudflare"
    assert t.app == "my-app" and t.configured
    ice = t.get_ice()
    c = mnet.calls[0]
    assert c["url"] == f"https://my-app.metered.live/api/v1/turn/credentials?apiKey={M_KEY}"
    assert c["method"] == "GET" and c["body"] is None and c["context"] is not None and c["timeout"]
    # 相同帳密合併成一組，TURN 組排在前面，STUN 組在後
    assert ice[0] == dict(M_CRED, urls=[f"turn:{M_HOST}:80", f"turn:{M_HOST}:80?transport=tcp",
                                        f"turn:{M_HOST}:443", f"turns:{M_HOST}:443?transport=tcp"])
    assert ice[1] == {"urls": ["stun:stun.relay.metered.ca:80"]}
    st = t.status()
    assert st == {"configured": True, "ok": True, "error": None, "expires": int(clk.t + 86400)}
    assert M_KEY not in repr(t)
    assert pairing.clean_ice(ice)                          # 符合位置訊息格式


def test_metered_merge_caps_and_keeps_turns443(mnet):
    from pocketdesk import pairing
    many = [dict(M_CRED, urls=f"turn:h{i}.metered.ca:3478") for i in range(10)]
    many += [dict(M_CRED, urls=f"turn:{M_HOST}:53"),                       # 53 埠被濾掉
             dict(M_CRED, urls=f"turns:{M_HOST}:5349?transport=tcp"),
             dict(M_CRED, urls=f"turn:{M_HOST}:80"),
             dict(M_CRED, urls=f"turn:{M_HOST}:443?transport=tcp"),
             dict(M_CRED, urls=f"turns:{M_HOST}:443?transport=tcp"),
             dict(M_CRED, urls=f"turn:{M_HOST}:80")]                        # 重複網址
    others = [{"urls": f"turn:r{i}.metered.ca:443", "username": f"u{i}", "credential": "c"} for i in range(5)]
    mnet.default = [{"urls": "stun:stun.relay.metered.ca:80"}] + many + others
    ice = turn.MeteredTurn("app", M_KEY, clock=Clock()).get_ice()
    assert len(ice) == turn.MAX_SERVERS and all(len(s["urls"]) <= turn.MAX_URLS for s in ice)
    first = ice[0]["urls"]
    assert len(first) == 8 and len(set(first)) == 8
    for u in (f"turns:{M_HOST}:443?transport=tcp", f"turn:{M_HOST}:80", f"turn:{M_HOST}:443?transport=tcp",
              f"turns:{M_HOST}:5349?transport=tcp"):
        assert u in first
    assert f"turn:{M_HOST}:53" not in first
    assert all(turn._has_turn([s]) for s in ice)                           # STUN 組被擠掉
    assert pairing.clean_ice(ice) == ice


def test_metered_merge_unit():
    assert turn.merge_ice("junk") == [] and turn.merge_ice([1, None, {"urls": 5}]) == []
    one = turn.merge_ice({"urls": ["turn:x:80"], "username": "u", "credential": "c"})
    assert one == [{"urls": ["turn:x:80"], "username": "u", "credential": "c"}]
    assert turn.merge_ice([{"urls": ["turn:x"], "credential": 5}]) == []


def test_metered_merge_keeps_turns443_group_over_cap():
    # 超過 MAX_SERVERS 組不同憑證時，只有 turns:443 的那組也不能被截掉
    raw = [{"urls": f"turn:h{i}.example:3478", "username": f"u{i}", "credential": "c"} for i in range(4)]
    raw += [{"urls": "stun:s.example:80"},
            {"urls": "turns:a.example:443?transport=tcp", "username": "t", "credential": "c"}]
    out = turn.merge_ice(raw)
    assert len(out) == turn.MAX_SERVERS
    assert out[0]["urls"] == ["turns:a.example:443?transport=tcp"]
    assert all(turn._has_turn([s]) for s in out)


@pytest.mark.parametrize("code", [401, 403])
def test_metered_auth_error(mnet, code):
    mnet.results = [_http(code)]
    t = turn.MeteredTurn("app", M_KEY, clock=Clock())
    r = t.test()
    assert r["ok"] is False and str(code) in r["error"] and "API Key" in r["error"]
    assert M_KEY not in r["error"] and "metered.live" not in r["error"]


def test_metered_other_http_errors(mnet):
    t = turn.MeteredTurn("app", M_KEY, clock=Clock())
    mnet.results = [_http(404)]
    assert "App 名稱" in t.test()["error"]
    mnet.results = [_http(429)]
    assert "額度" in t.test()["error"]
    mnet.results = [_http(500)]
    assert "HTTP 500" in t.test()["error"]
    mnet.results = [b"not json"]
    assert "格式" in t.test()["error"]
    mnet.results = [[{"urls": "stun:stun.relay.metered.ca:80"}]]
    assert "TURN" in t.test()["error"]                     # 只有 STUN 不算成功
    mnet.results = [{"error": f"Invalid apiKey={M_KEY}"}]
    err = t.test()["error"]
    assert "Open Relay 回應錯誤" in err and M_KEY not in err


def test_metered_network_error_scrubs_key_and_url(mnet, caplog):
    url = f"https://app.metered.live/api/v1/turn/credentials?apiKey={M_KEY}"
    t = turn.MeteredTurn("app", M_KEY, clock=Clock())
    for exc in (urllib.error.URLError(f"failed for {url}"), ValueError(f"unknown url type: {url}"),
                OSError(f"connect {M_KEY}"), urllib.error.URLError(OSError("getaddrinfo failed"))):
        mnet.results = [exc]
        t._retry_at = 0.0
        with caplog.at_level("DEBUG", logger="pocketdesk.turn"):
            r = t.test()
        assert r["ok"] is False and "Open Relay" in r["error"]
        assert M_KEY not in r["error"] and "apiKey=S" not in r["error"] and url not in r["error"]
        assert M_KEY not in t.error and M_KEY not in json.dumps(t.status(), ensure_ascii=False)
    assert "getaddrinfo" in t.error
    assert M_KEY not in caplog.text and "metered.live/api" not in caplog.text


def test_metered_retry_backoff_and_refresh(mnet):
    clk = Clock()
    t = turn.MeteredTurn("app", M_KEY, clock=clk)
    good = t.get_ice()
    clk.t += 11 * 3600                 # 12 小時內：用快取
    assert t.get_ice() == good and len(mnet.calls) == 1
    clk.t += 2 * 3600                  # 超過 12 小時：更新
    mnet.results = [urllib.error.URLError("down")]
    assert t.get_ice() == good         # 失敗 → 仍用 24 小時內有效的舊憑證
    assert t.state == "error" and t.status()["ok"] is False
    n = len(mnet.calls)
    clk.t += 30
    assert t.get_ice() == good and len(mnet.calls) == n       # 退避期間不重打
    clk.t += turn.RETRY_AFTER
    assert t.get_ice() == good and len(mnet.calls) == n + 1   # 退避結束重試成功
    assert t.state == "ok" and t.error is None and t.expires == int(clk.t + 86400)


def test_metered_not_configured(mnet):
    for app, key in [("", M_KEY), ("app", ""), ("bad_app", M_KEY), ("-app", M_KEY), ("a" * 64, M_KEY),
                     ("app", "bad key"), ("app", "k" * 257)]:
        t = turn.MeteredTurn(app, key)
        assert not t.configured and t.get_ice() == [] and t.status()["configured"] is False
        r = t.test()
        assert r["ok"] is False and r["servers"] == 0 and "Open Relay" in r["error"]
    assert mnet.calls == []


def test_metered_status_and_peek(mnet):
    clk = Clock()
    t = turn.MeteredTurn("app", M_KEY, clock=clk)
    assert t.status() == {"configured": True, "ok": False, "error": None, "expires": None}
    assert t.peek() == [] and mnet.calls == []
    assert t.test() == {"ok": True, "servers": 2}
    assert t.peek()
    clk.t += 86401
    assert t.peek() == [] and t.status()["ok"] is False
