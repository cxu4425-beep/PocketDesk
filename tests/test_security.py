"""security：RateLimiter (假時鐘)、check_key、origin_ok、client_ip；logsetup 遮罩金鑰。"""
import logging
from unittest import mock

import pytest
from aiohttp.test_utils import make_mocked_request

from pocketdesk import logsetup
from pocketdesk.security import RateLimiter, check_key, client_ip, origin_ok


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


# ---------------------------------------------------------------- RateLimiter

def test_blocks_after_ten_failures():
    clk = FakeClock()
    rl = RateLimiter(clock=clk)
    for _ in range(9):
        rl.fail("1.2.3.4")
        assert not rl.is_blocked("1.2.3.4")
    rl.fail("1.2.3.4")
    assert rl.is_blocked("1.2.3.4")
    assert not rl.is_blocked("5.6.7.8")


def test_block_expires_after_15_minutes():
    clk = FakeClock()
    rl = RateLimiter(clock=clk)
    for _ in range(10):
        rl.fail("ip")
    clk.advance(899)
    assert rl.is_blocked("ip")
    clk.advance(2)
    assert not rl.is_blocked("ip")
    # 解除後重新計數
    rl.fail("ip")
    assert not rl.is_blocked("ip")


def test_window_slides():
    clk = FakeClock()
    rl = RateLimiter(clock=clk)
    for _ in range(9):
        rl.fail("ip")
    clk.advance(301)  # 前 9 次已過 5 分鐘窗口
    rl.fail("ip")
    assert not rl.is_blocked("ip")
    for _ in range(8):
        rl.fail("ip")
    assert not rl.is_blocked("ip")
    rl.fail("ip")
    assert rl.is_blocked("ip")


def test_success_resets_failures():
    clk = FakeClock()
    rl = RateLimiter(clock=clk)
    for _ in range(9):
        rl.fail("ip")
    rl.success("ip")
    rl.fail("ip")
    assert not rl.is_blocked("ip")


def test_custom_limits_and_purge():
    clk = FakeClock()
    rl = RateLimiter(max_failures=2, window=10, block=5, clock=clk)
    rl.fail("a")
    rl.fail("a")
    assert rl.is_blocked("a")
    for i in range(600):  # 觸發定期清理
        rl.fail(f"10.0.{i // 256}.{i % 256}")
        clk.advance(1)
    assert len(rl._fails) < 256  # 每 256 次清一次；沒清的話會有 600 筆
    assert not rl.is_blocked("a")


def test_tracked_ip_cap():
    clk = FakeClock()
    rl = RateLimiter(clock=clk)
    rl.MAX_TRACKED = 100
    for i in range(1000):
        rl.fail(f"ip{i}")
    assert len(rl._fails) <= 100


# ---------------------------------------------------------------- check_key

def test_check_key():
    assert check_key("secret-key", "secret-key")
    assert not check_key("secret-kez", "secret-key")
    assert not check_key("secret", "secret-key")
    assert not check_key(None, "secret-key")
    assert not check_key("", "secret-key")
    assert not check_key("x", "")
    assert not check_key("中文金鑰", "secret-key")          # 非 ASCII 不丟例外
    assert check_key("中文金鑰", "中文金鑰")
    assert not check_key("\udcff", "secret-key")            # 孤立代理字元
    assert not check_key(123, "secret-key")                 # type: ignore[arg-type]


# ---------------------------------------------------------------- origin_ok

def req(headers, remote=None):
    t = mock.Mock()
    t.get_extra_info.side_effect = lambda k, d=None: (remote, 5555) if k == "peername" and remote else d
    return make_mocked_request("GET", "/api/x", headers=headers, transport=t)


@pytest.mark.parametrize("host,origin,ok", [
    ("192.168.0.5:8443", None, True),
    ("192.168.0.5:8443", "https://192.168.0.5:8443", True),
    ("127.0.0.1:8000", "http://127.0.0.1:8000", True),
    ("abc.trycloudflare.com", "https://abc.trycloudflare.com", True),
    ("ABC.trycloudflare.com", "https://abc.TRYCLOUDFLARE.com", True),
    ("abc.trycloudflare.com:443", "https://abc.trycloudflare.com", True),
    ("[::1]:8000", "http://[::1]:8000", True),
    ("192.168.0.5:8443", "https://evil.com", False),
    ("192.168.0.5:8443", "https://192.168.0.5:9999", False),
    ("192.168.0.5:8443", "https://192.168.0.5", False),
    ("127.0.0.1:8000", "http://localhost:8000", False),
    ("127.0.0.1:8000", "null", False),
    ("127.0.0.1:8000", "", False),
    ("127.0.0.1:8000", "file://", False),
    ("127.0.0.1:8000", "http://127.0.0.1:8000.evil.com", False),
    ("127.0.0.1:8000", "http://user@127.0.0.1:8000", False),
    ("127.0.0.1:8000", "http://127.0.0.1:abc", False),
    ("", "http://127.0.0.1:8000", False),
])
def test_origin_ok(host, origin, ok):
    h = {"Host": host} if host else {}
    if origin is not None:
        h["Origin"] = origin
    assert origin_ok(req(h)) is ok


# ---------------------------------------------------------------- client_ip

def test_client_ip_uses_remote_by_default():
    r = req({"Host": "x", "CF-Connecting-IP": "203.0.113.7"}, remote="192.168.0.9")
    assert client_ip(r, trust_cf=False) == "192.168.0.9"


def test_client_ip_trusts_cf_only_on_tunnel():
    r = req({"Host": "x", "CF-Connecting-IP": " 203.0.113.7 "}, remote="127.0.0.1")
    assert client_ip(r, trust_cf=True) == "203.0.113.7"
    r6 = req({"Host": "x", "CF-Connecting-IP": "2001:DB8::1"}, remote="127.0.0.1")
    assert client_ip(r6, trust_cf=True) == "2001:db8::1"


def test_client_ip_rejects_garbage_cf_header():
    r = req({"Host": "x", "CF-Connecting-IP": "not-an-ip"}, remote="127.0.0.1")
    assert client_ip(r, trust_cf=True) == "127.0.0.1"


def test_client_ip_unknown():
    assert client_ip(req({"Host": "x"}), trust_cf=False) == "unknown"


# ---------------------------------------------------------------- logsetup 遮罩

@pytest.mark.parametrize("raw,secret", [
    ('GET /api/phone/ws?role=phone&key=SuperSecret123 HTTP/1.1', "SuperSecret123"),
    ("open http://127.0.0.1:8000/admin#k=SuperSecret123", "SuperSecret123"),
    ("headers {'X-PD-Key': 'SuperSecret123'}", "SuperSecret123"),
    ('{"access_key": "SuperSecret123"}', "SuperSecret123"),
])
def test_redact(raw, secret):
    out = logsetup.redact(raw)
    assert secret not in out and "***" in out


def test_logsetup_writes_redacted_file(tmp_path, monkeypatch):
    monkeypatch.setenv("POCKETDESK_HOME", str(tmp_path))
    path = logsetup.setup(console=False, level=logging.INFO)
    try:
        logging.getLogger("aiohttp.access").info("GET %s", "/api/phone/ws?role=viewer&key=TopSecretKey")
        for h in logging.getLogger().handlers:
            h.flush()
        text = path.read_text(encoding="utf-8")
        assert "TopSecretKey" not in text and "key=***" in text
        assert path.parent == tmp_path / "logs"
    finally:
        root = logging.getLogger()
        for h in list(logsetup._installed):
            root.removeHandler(h)
            h.close()
        logsetup._installed.clear()
