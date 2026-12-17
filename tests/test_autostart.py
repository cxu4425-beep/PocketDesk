"""autostart：假的 winreg，不碰真正的登錄檔。"""
import sys

from pocketdesk import autostart


class FakeKey:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values = {}

    def OpenKey(self, root, path, res, access):
        assert root == "HKCU" and path == autostart.RUN_KEY
        return FakeKey(self.values)

    def CreateKeyEx(self, root, path, res, access):
        assert root == "HKCU" and path == autostart.RUN_KEY
        return FakeKey(self.values)

    def QueryValueEx(self, k, name):
        if name not in k.store:
            raise FileNotFoundError(name)
        return k.store[name], self.REG_SZ

    def SetValueEx(self, k, name, res, typ, value):
        k.store[name] = value

    def DeleteValue(self, k, name):
        if name not in k.store:
            raise FileNotFoundError(name)
        del k.store[name]


def test_set_and_query(monkeypatch):
    reg = FakeWinreg()
    monkeypatch.setattr(autostart, "_winreg", lambda: reg)
    assert autostart.is_enabled() is False
    autostart.set_enabled(True)
    assert autostart.is_enabled() is True
    assert reg.values["PocketDesk"].endswith("--minimized")
    autostart.set_enabled(False)
    assert autostart.is_enabled() is False
    autostart.set_enabled(False)          # 已經關閉也不出錯


def test_command_dev_and_frozen(monkeypatch, tmp_path):
    cmd = autostart.command()
    assert cmd.endswith("--minimized")
    assert "pocketdesk" in cmd
    exe = tmp_path / "PocketDesk.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert autostart.command() == f'"{exe.resolve()}" --minimized'
