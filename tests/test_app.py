"""app.py：不建托盤/視窗、不開瀏覽器、不啟動 Host，只測純邏輯。"""
import time
import types

from pocketdesk import app


def test_open_url_waits_when_asked(monkeypatch):
    # 第二個執行個體開完控制台就結束：daemon 執行緒必須先跑完 (否則瀏覽器根本沒開)
    opened = []

    def slow_open(url):
        time.sleep(0.2)
        opened.append(url)

    monkeypatch.setattr(app.webbrowser, "open", slow_open)
    app._open_url("http://127.0.0.1:18000/admin", wait=5)
    assert opened == ["http://127.0.0.1:18000/admin"]


def test_second_instance_opens_existing_admin(monkeypatch):
    calls = []
    monkeypatch.setattr(app, "_acquire_instance", lambda wait=0.0: False)
    monkeypatch.setattr(app, "_existing_admin_url", lambda: "http://127.0.0.1:18000/admin#k=x")
    monkeypatch.setattr(app, "_open_url", lambda url, wait=0.0: calls.append((url, wait)))
    monkeypatch.setattr(app, "_set_dpi_awareness", lambda: None)
    assert app.main([]) == 0
    assert calls and calls[0][0].endswith("#k=x") and calls[0][1] > 0


def _app(argv, settings_port=18000, bound_port=18000):
    a = app.App(app.parse_args(argv))
    a.store = types.SimpleNamespace(settings=types.SimpleNamespace(local_port=settings_port))
    a.host = types.SimpleNamespace(local_port=bound_port)
    return a


def test_restart_opens_admin_only_when_local_port_moves():
    a = _app([])
    assert "--open-admin" not in a._restart_command()[0]
    a = _app([], settings_port=18010, bound_port=18000)
    cmd = a._restart_command()[0]
    assert "--restart" in cmd and "--open-admin" in cmd
    assert _app(["--restart"])._want_admin() is False
    assert _app(["--restart", "--open-admin"])._want_admin() is True
