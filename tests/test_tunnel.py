"""Tunnel：用假的 cloudflared (python 腳本印 stderr)，不連網、不啟動真正的通道。"""
import sys
import threading
import time

import pytest

from pocketdesk import tunnel

FAKE = r"""
import sys, time
w = sys.stderr.write
w("ERR failed to request quick Tunnel: Post https://api.trycloudflare.com/tunnel\n")
w("INF |  https://fake-words-here.trycloudflare.com  |\n")
w("INF Registered tunnel connection connIndex=0\n")
sys.stderr.flush()
time.sleep(float(sys.argv[1]))
"""


class FakeTunnel(tunnel.Tunnel):
    life = "0.3"

    def _command(self, exe):
        return [sys.executable, "-c", FAKE, self.life]


def _wait(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def fake_exe(monkeypatch):
    monkeypatch.setattr(tunnel, "find_cloudflared", lambda: sys.executable)
    monkeypatch.setattr(tunnel, "download_cloudflared",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不可下載")))
    monkeypatch.setattr(tunnel, "RESTART_DELAY", 0.2)


def test_url_and_restart(fake_exe):
    urls, states = [], []
    lock = threading.Lock()

    def on_url(u):
        with lock:
            urls.append(u)

    t = FakeTunnel(18999, on_url, states.append)
    t.start()
    try:
        # 忽略錯誤訊息中的 api.trycloudflare.com；行程結束 → on_url(None) → reconnecting → 重開
        assert _wait(lambda: urls.count("https://fake-words-here.trycloudflare.com") >= 2)
        assert "https://api.trycloudflare.com" not in urls
        assert None in urls
        assert "connected" in states and "reconnecting" in states
    finally:
        t.stop()
        t.join(10)
    assert not t.is_alive()
    assert t.state == "stopped"


def test_stop_kills_process(fake_exe):
    t = FakeTunnel(18999, lambda u: None)
    t.life = "60"
    t.start()
    assert _wait(lambda: t.state == "connected")
    proc = t.proc
    t.stop()
    t.join(10)
    assert proc.poll() is not None
    assert t.state == "stopped"


def test_download_failure_state(monkeypatch):
    monkeypatch.setattr(tunnel, "find_cloudflared", lambda: None)

    def fail(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(tunnel, "download_cloudflared", fail)
    t = tunnel.Tunnel(18999, lambda u: None)
    t.start()
    try:
        assert _wait(lambda: t.state.startswith("error:"))
    finally:
        t.stop()
        t.join(10)
    assert t.state == "stopped"


def test_signer_must_match_exactly():
    assert tunnel.signer_ok("Cloudflare, Inc.")
    for bad in (None, "", "Cloudflare Tools Ltd", "CloudflareX", "cloudflare, inc. evil"):
        assert not tunnel.signer_ok(bad), bad


def test_cloudflared_errors_reach_log(fake_exe, caplog):
    t = FakeTunnel(18999, lambda u: None)
    with caplog.at_level("INFO", logger="pocketdesk.tunnel"):
        t.start()
        try:
            assert _wait(lambda: t.state == "connected")
        finally:
            t.stop()
            t.join(10)
    warn = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("failed to request quick Tunnel" in m for m in warn)
    assert not any("Registered tunnel connection" in m for m in warn)


class _FakeResp:
    def __init__(self, size):
        self.headers = {"Content-Length": str(size)}
        self.left = size

    def read(self, n):
        n = min(n, self.left)
        self.left -= n
        return b"MZ" + b"\0" * (n - 2) if n else b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_cancel_and_unique_part(monkeypatch, tmp_path):
    tmp_path = tmp_path / "dl"
    # 不連網：urlopen 換成假的；halt 設定就中止且不留下暫存檔
    monkeypatch.setattr(tunnel.urllib.request, "urlopen", lambda req, timeout=None: _FakeResp(tunnel.MIN_SIZE))
    halt = threading.Event()
    halt.set()
    with pytest.raises(RuntimeError, match="取消"):
        tunnel.download_cloudflared(tmp_path, halt=halt)
    assert not list(tmp_path.iterdir())
    seen = []
    monkeypatch.setattr(tunnel, "verify_signature", lambda p: (seen.append(p.name), (False, None))[1])
    with pytest.raises(RuntimeError, match="簽章"):
        tunnel.download_cloudflared(tmp_path)
    with pytest.raises(RuntimeError, match="簽章"):
        tunnel.download_cloudflared(tmp_path)
    assert len(set(seen)) == 2 and all(n.endswith(".part") and n != "cloudflared.exe.part" for n in seen)
    assert not list(tmp_path.iterdir())


def test_command_uses_http2():
    cmd = tunnel.Tunnel(18999, lambda u: None)._command("cloudflared.exe")
    assert cmd[0] == "cloudflared.exe" and cmd[1] == "tunnel"
    i = cmd.index("--protocol")
    assert cmd[i + 1] == "http2"
    assert cmd[cmd.index("--url") + 1] == "http://127.0.0.1:18999"
