"""config：預設產生、原子寫入、update 驗證、reset_pairing、subscribe；paths 測試隔離。"""
import json
import threading

import pytest

from pocketdesk import config, pairing, paths
from pocketdesk.config import QUALITY_PRESETS, ConfigStore, Settings


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("POCKETDESK_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def store(tmp_path):
    s = ConfigStore(tmp_path / "config.json")
    s.load()
    return s


# ---------------------------------------------------------------- paths

def test_paths_follow_env(isolated_home):
    assert paths.home() == isolated_home and isolated_home.is_dir()
    assert paths.config_path() == isolated_home / "config.json"
    assert paths.log_dir() == isolated_home / "logs" and paths.log_dir().is_dir()
    assert paths.cert_dir() == isolated_home / "certs"
    assert paths.bin_dir() == isolated_home / "bin"
    assert paths.downloads_dir() == isolated_home / "downloads"
    assert paths.resource_path("web", "client.html").parent.name == "web"


def test_default_path_uses_home(isolated_home):
    s = ConfigStore()
    s.load()
    assert (isolated_home / "config.json").exists()


# ---------------------------------------------------------------- load

def test_first_load_generates_and_saves(tmp_path):
    p = tmp_path / "config.json"
    s = ConfigStore(p).load()
    assert pairing.is_valid(s.pair_code) and len(s.pair_code) == 19
    assert len(s.access_key) >= 40
    assert s.device_name
    assert s.local_port == 8000 and s.lan_port == 8443 and s.quality == "balanced"
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["pair_code"] == s.pair_code and data["access_key"] == s.access_key
    # 第二次載入值不變
    again = ConfigStore(p).load()
    assert again == s


def test_settings_property_is_copy(store):
    s = store.settings
    s.fps = 5
    assert store.settings.fps == 0


def test_corrupt_file_backed_up(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{not json", encoding="utf-8")
    s = ConfigStore(p).load()
    assert pairing.is_valid(s.pair_code)
    assert (tmp_path / "config.json.bad").read_text(encoding="utf-8") == "{not json"
    assert json.loads(p.read_text(encoding="utf-8"))["pair_code"] == s.pair_code


def test_non_object_json_is_corrupt(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("[1,2,3]", encoding="utf-8")
    assert pairing.is_valid(ConfigStore(p).load().pair_code)


def test_bad_fields_fall_back_to_defaults(tmp_path):
    p = tmp_path / "config.json"
    code = pairing.new_code()
    p.write_text(json.dumps({
        "pair_code": code, "access_key": "x" * 43, "device_name": "PC",
        "fps": "fast", "quality": "ultra", "internet": "yes", "local_port": 80,
        "monitor": 2, "unknown_key": 1,
    }), encoding="utf-8")
    s = ConfigStore(p).load()
    assert s.pair_code == code and s.access_key == "x" * 43 and s.device_name == "PC"
    assert s.fps == 0 and s.quality == "balanced" and s.internet is True and s.local_port == 8000
    assert s.monitor == 2
    assert "unknown_key" not in json.loads(p.read_text(encoding="utf-8"))


def test_v1_config_gets_new_pairing(tmp_path):
    # v1 的 12 字配對碼不相容 → 重新產生
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"pair_code": "MKWX-ZFQF-VNAQ", "key": "abc"}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert s.pair_code != "MKWX-ZFQF-VNAQ" and pairing.is_valid(s.pair_code)


# ---------------------------------------------------------------- 原子寫入

def test_atomic_write_no_tmp_left(store):
    store.update(fps=20)
    files = sorted(f.name for f in store.path.parent.iterdir())
    assert "config.json.tmp" not in files
    assert json.loads(store.path.read_text(encoding="utf-8"))["fps"] == 20


def test_atomic_write_failure_keeps_old_file(store, monkeypatch):
    store.update(fps=20)
    before = store.path.read_text(encoding="utf-8")

    def broken_replace(a, b):
        raise OSError("disk full")
    monkeypatch.setattr(config.os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.update(fps=25)
    assert store.path.read_text(encoding="utf-8") == before


def test_concurrent_updates_are_safe(store):
    errors = []

    def worker(n):
        try:
            for i in range(20):
                store.update(fps=1 + (n * 20 + i) % 60)
        except Exception as e:  # pragma: no cover
            errors.append(e)
    ts = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert data["fps"] == store.settings.fps


# ---------------------------------------------------------------- update 驗證

def test_update_applies_and_persists(store):
    s = store.update(quality="sharp", fps=60, allow_control=False, turn_url="turn:1.2.3.4:3478",
                     device_name="  我的電腦  ")
    assert s.quality == "sharp" and s.fps == 60 and s.allow_control is False
    assert s.device_name == "我的電腦"
    again = ConfigStore(store.path).load()
    assert again.quality == "sharp" and again.device_name == "我的電腦"


@pytest.mark.parametrize("changes", [
    {"nope": 1},
    {"quality": "ultra"},
    {"local_port": 80},
    {"local_port": 70000},
    {"lan_port": 1023},
    {"local_port": "8000"},
    {"fps": -1},
    {"fps": 61},
    {"cfg_v": 3},
    {"cf_turn_key_id": "abc-123"},
    {"cf_turn_key_id": "a" * 129},
    {"cf_turn_key_id": 5},
    {"cf_turn_token": "has space"},
    {"cf_turn_token": "x" * 513},
    {"cf_turn_token": "中文"},
    {"metered_app": "-abc"},
    {"metered_app": "abc-"},
    {"metered_app": "my_app"},
    {"metered_app": "my.app"},
    {"metered_app": "myapp.metered.live"},
    {"metered_app": "a" * 64},
    {"metered_app": 5},
    {"metered_key": "has space"},
    {"metered_key": "key.with.dot"},
    {"metered_key": "k" * 257},
    {"metered_key": "中文"},
    {"fps": True},
    {"monitor": 0},
    {"internet": 1},
    {"allow_control": "false"},
    {"turn_url": "http://evil"},
    {"device_name": ""},
    {"device_name": "x" * 65},
    {"pair_code": "ABCD-EFGH-JKLM-NPQR"},
    {"access_key": "weak"},
    {"local_port": 8443},              # local == lan
    {"local_port": 8442},              # tunnel = local+1 == lan
    {"local_port": 8435},              # 換埠範圍重疊
    {"lan_port": 8005},
])
def test_update_rejects(store, changes):
    before = store.settings
    with pytest.raises(ValueError):
        store.update(**changes)
    assert store.settings == before


def test_update_is_all_or_nothing(store):
    with pytest.raises(ValueError):
        store.update(fps=10, quality="bogus")
    assert store.settings.fps == 0


def test_valid_port_change(store):
    s = store.update(local_port=9000, lan_port=9443)
    assert (s.local_port, s.lan_port) == (9000, 9443)


def test_quality_presets_shape():
    assert set(QUALITY_PRESETS) == {"smooth", "balanced", "sharp"}
    for p in QUALITY_PRESETS.values():
        assert {"max_width", "max_height", "fps", "bitrate", "max_bitrate", "jpeg", "label"} <= set(p)
        assert p["max_bitrate"] >= p["bitrate"]
    assert Settings().quality == "balanced"
    q = QUALITY_PRESETS
    assert (q["smooth"]["max_width"], q["smooth"]["max_height"], q["smooth"]["fps"]) == (1280, 720, 30)
    assert (q["balanced"]["max_width"], q["balanced"]["max_height"], q["balanced"]["fps"]) == (1280, 720, 60)
    assert (q["sharp"]["max_width"], q["sharp"]["max_height"], q["sharp"]["fps"]) == (1920, 1080, 30)
    assert q["balanced"]["bitrate"] == 6_000_000 and q["sharp"]["max_bitrate"] == 12_000_000


def test_effective_fps():
    s = Settings()
    assert s.fps == 0 and config.effective_fps(s) == 60          # 流暢 = 60
    s.quality = "sharp"
    assert config.effective_fps(s) == 30
    s.fps = 15
    assert config.effective_fps(s) == 15                          # 進階覆寫
    s.quality, s.fps = "bogus", 0
    assert config.effective_fps(s) == 60 and config.preset_of(s) is QUALITY_PRESETS["balanced"]


# ---------------------------------------------------------------- v2.0 → v2.1 遷移 / Cloudflare TURN

def test_v20_config_migrates_quality_and_fps(tmp_path):
    p = tmp_path / "config.json"
    code = pairing.new_code()
    p.write_text(json.dumps({"pair_code": code, "access_key": "x" * 43, "device_name": "PC",
                             "quality": "sharp", "fps": 30, "turn_url": "turn:1.2.3.4"}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert (s.quality, s.fps, s.cfg_v) == ("balanced", 0, 2)
    assert s.pair_code == code and s.turn_url == "turn:1.2.3.4"
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["cfg_v"] == 2 and data["quality"] == "balanced" and data["fps"] == 0


@pytest.mark.parametrize("bad_v", [1, 0, "2", True, None])
def test_old_or_bad_cfg_v_migrates(tmp_path, bad_v):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"quality": "smooth", "fps": 45, "cfg_v": bad_v}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert (s.quality, s.fps, s.cfg_v) == ("balanced", 0, 2)


def test_v21_config_keeps_choice(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"quality": "sharp", "fps": 45, "cfg_v": 2}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert (s.quality, s.fps, s.cfg_v) == ("sharp", 45, 2)
    s2 = ConfigStore(p).load()       # 再載入也不會被遷移
    assert (s2.quality, s2.fps) == ("sharp", 45)


def test_fps_zero_and_cf_turn_fields(store):
    s = store.update(fps=0, cf_turn_key_id="  abcDEF0123  ", cf_turn_token=" tok_EN-1.2 ")
    assert s.fps == 0 and s.cf_turn_key_id == "abcDEF0123" and s.cf_turn_token == "tok_EN-1.2"
    again = ConfigStore(store.path).load()
    assert again.cf_turn_key_id == "abcDEF0123" and again.cf_turn_token == "tok_EN-1.2"
    s = store.update(cf_turn_key_id="", cf_turn_token="")        # 清空 = 停用
    assert s.cf_turn_key_id == "" and s.cf_turn_token == ""


# ---------------------------------------------------------------- reset_pairing / subscribe

def test_reset_pairing(store):
    old = store.settings
    seen = []
    store.subscribe(lambda s, keys: seen.append((s, keys)))
    new = store.reset_pairing()
    assert new.pair_code != old.pair_code and new.access_key != old.access_key
    assert pairing.is_valid(new.pair_code)
    assert seen and seen[0][1] == {"pair_code", "access_key"}
    assert ConfigStore(store.path).load().access_key == new.access_key


def test_subscribe_receives_changed_keys(store):
    seen = []
    store.subscribe(lambda s, keys: seen.append((s.fps, s.quality, keys)))
    store.update(fps=15, quality="balanced")  # quality 沒變
    assert seen == [(15, "balanced", {"fps"})]
    store.update(fps=15)                       # 完全沒變 → 不通知
    assert len(seen) == 1


def test_subscriber_exception_does_not_break_update(store):
    seen = []

    def bad(s, keys):
        raise RuntimeError("boom")
    store.subscribe(bad)
    store.subscribe(lambda s, keys: seen.append(keys))
    s = store.update(monitor=2)
    assert s.monitor == 2 and seen == [{"monitor"}]


def test_subscriber_can_read_store_without_deadlock(store):
    out = []
    store.subscribe(lambda s, keys: out.append(store.settings.fps))
    t = threading.Thread(target=store.update, kwargs={"fps": 12})
    t.start()
    t.join(3)
    assert not t.is_alive() and out == [12]


# ---------------------------------------------------------------- v2.1.1：Open Relay (Metered) TURN

def test_metered_fields(store):
    s = store.update(metered_app="  My-App01 ", metered_key=" Ab_cd-EF09 ")
    assert s.metered_app == "my-app01" and s.metered_key == "Ab_cd-EF09"      # App 名稱轉小寫
    again = ConfigStore(store.path).load()
    assert again.metered_app == "my-app01" and again.metered_key == "Ab_cd-EF09"
    assert store.update(metered_app="a" * 63, metered_key="k" * 256).metered_app == "a" * 63
    assert store.update(metered_app="x").metered_app == "x"                  # 單一字元也可以
    s = store.update(metered_app="", metered_key="")                         # 清空 = 停用
    assert s.metered_app == "" and s.metered_key == ""


def test_metered_bad_values_rejected_atomically(store):
    store.update(metered_app="good", metered_key="key1")
    with pytest.raises(ValueError, match="App"):
        store.update(metered_app="bad_name!", metered_key="key2")
    s = store.settings
    assert s.metered_app == "good" and s.metered_key == "key1"
    with pytest.raises(ValueError, match="API Key"):
        store.update(metered_key="bad key")


def test_old_config_without_metered_loads(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"pair_code": pairing.new_code(), "access_key": "x" * 43, "device_name": "PC",
                             "cfg_v": 2, "cf_turn_key_id": "abc", "cf_turn_token": "tok"}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert s.metered_app == "" and s.metered_key == "" and s.cf_turn_key_id == "abc"
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["metered_app"] == "" and data["metered_key"] == ""


def test_bad_metered_in_file_falls_back(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"cfg_v": 2, "metered_app": "Bad App", "metered_key": "ok_key"}), encoding="utf-8")
    s = ConfigStore(p).load()
    assert s.metered_app == "" and s.metered_key == "ok_key"
    p.write_text(json.dumps({"cfg_v": 2, "metered_app": "UPPER"}), encoding="utf-8")
    assert ConfigStore(p).load().metered_app == "upper"
