"""pairing：配對碼、金鑰推導 (固定向量)、加解密、位置資訊驗證、Publisher (不連網)。"""
import base64
import json
import threading
import time
import urllib.request

import pytest

from pocketdesk import pairing

# 固定向量：hashlib 計算，並以 cryptography PBKDF2HMAC 與 Java PBKDF2WithHmacSHA256 交叉確認
VECTOR_CODE = "ABCD-EFGH-JKLM-NPQR"
VECTOR_TOPIC = "pd-661d5f5e58be7e5c0d88532c884ee6df"
VECTOR_KEY = "0050e44c1304803a4900f30f987698e52c98461180adf5a3b3b71061a330e79e"


# ---------------------------------------------------------------- 配對碼

def test_new_code_format():
    for _ in range(200):
        c = pairing.new_code()
        assert len(c) == 19
        groups = c.split("-")
        assert len(groups) == 4 and all(len(g) == 4 for g in groups)
        assert all(ch in pairing.ALPHABET for ch in c.replace("-", ""))
        assert pairing.is_valid(c)


def test_new_code_entropy():
    codes = {pairing.new_code() for _ in range(1000)}
    assert len(codes) == 1000
    # 每個字元都用得到 (16000 個字元抽 32 種，任一沒出現的機率可忽略)
    used = set("".join(codes).replace("-", ""))
    assert used == set(pairing.ALPHABET)


def test_normalize():
    assert pairing.normalize(" abcd-efgh jklm.npqr ") == "ABCDEFGHJKLMNPQR"
    assert pairing.normalize("ab中文cd") == "ABCD"
    assert pairing.normalize("") == ""
    assert pairing.normalize(None) == ""  # type: ignore[arg-type]


def test_is_valid():
    assert pairing.is_valid("abcd-efgh-jklm-npqr")
    assert pairing.is_valid("ABCDEFGHJKLMNPQR")
    assert not pairing.is_valid("ABCD-EFGH-JKLM")            # v1 的 12 字碼
    assert not pairing.is_valid("ABCD-EFGH-JKLM-NPQ0")       # 0 不在字母表
    assert not pairing.is_valid("ABCD-EFGH-JKLM-NPQRS")
    assert not pairing.is_valid("IOIO-EFGH-JKLM-NPQR")


def test_format_code_and_uri():
    assert pairing.format_code("abcdefghjklmnpqr") == VECTOR_CODE
    uri = pairing.pair_uri("abcdefghjklmnpqr", "我的電腦 A&B")
    assert uri == "pocketdesk://pair?c=ABCD-EFGH-JKLM-NPQR&n=%E6%88%91%E7%9A%84%E9%9B%BB%E8%85%A6%20A%26B"


# ---------------------------------------------------------------- derive

def test_derive_fixed_vector():
    topic, key = pairing.derive(VECTOR_CODE)
    assert topic == VECTOR_TOPIC
    assert key.hex() == VECTOR_KEY
    assert len(key) == 32


def test_derive_matches_spec_formula():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    dk = PBKDF2HMAC(hashes.SHA256(), 48, b"PocketDesk/pair/v2", 200_000).derive(b"ABCDEFGHJKLMNPQR")
    assert "pd-" + dk[:16].hex() == VECTOR_TOPIC
    assert dk[16:].hex() == VECTOR_KEY


def test_derive_normalizes_and_caches():
    assert pairing.derive(" abcd efgh-jklm.npqr ") == pairing.derive(VECTOR_CODE)
    t0 = time.perf_counter()
    for _ in range(50):
        pairing.derive(VECTOR_CODE)
    assert time.perf_counter() - t0 < 0.5  # 有快取，不會每次跑 20 萬次
    assert pairing.derive("ZZZZ-ZZZZ-ZZZZ-ZZZZ")[0] != VECTOR_TOPIC


# ---------------------------------------------------------------- encrypt / decrypt

KEY = bytes.fromhex(VECTOR_KEY)


def test_encrypt_roundtrip_utf8():
    obj = {"v": 2, "name": "我的電腦", "lan": ["https://192.168.0.5:8443"], "tunnel": None}
    s = pairing.encrypt(KEY, obj)
    raw = base64.b64decode(s)
    assert len(raw) >= 12 + 16
    assert pairing.decrypt(KEY, s) == obj
    assert pairing.encrypt(KEY, obj) != s  # 每次 nonce 不同


def test_decrypt_wrong_aad_fails():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = b"\x01" * 12
    for aad in (None, b"PocketDesk/v1", b"other"):
        ct = AESGCM(KEY).encrypt(nonce, b'{"v":2}', aad)
        with pytest.raises(ValueError):
            pairing.decrypt(KEY, base64.b64encode(nonce + ct).decode())
    ok = AESGCM(KEY).encrypt(nonce, b'{"v":2}', pairing.AAD)
    assert pairing.decrypt(KEY, base64.b64encode(nonce + ok).decode()) == {"v": 2}


def test_decrypt_failures_are_valueerror():
    s = pairing.encrypt(KEY, {"a": 1})
    raw = bytearray(base64.b64decode(s))
    raw[-1] ^= 1
    bad_inputs = [
        base64.b64encode(bytes(raw)).decode(),        # 竄改
        "not base64 !!!",
        base64.b64encode(b"short").decode(),
        "",
    ]
    for bad in bad_inputs:
        with pytest.raises(ValueError):
            pairing.decrypt(KEY, bad)
    with pytest.raises(ValueError):
        pairing.decrypt(b"\x00" * 32, s)               # 金鑰錯
    # 合法加密但內容不是物件
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    n = b"\x02" * 12
    arr = base64.b64encode(n + AESGCM(KEY).encrypt(n, b"[1,2]", pairing.AAD)).decode()
    with pytest.raises(ValueError):
        pairing.decrypt(KEY, arr)


# ---------------------------------------------------------------- validate_payload

NOW = 1_760_000_000
GOOD = {"v": 2, "name": "DESKTOP-ABC", "lan": ["https://192.168.0.5:8443", "https://10.1.2.3:8444"],
        "tunnel": "https://abc-def.trycloudflare.com", "key": "k" * 43, "fp": "ab" * 32, "ts": NOW}


def test_validate_payload_ok():
    assert pairing.validate_payload(dict(GOOD), now=NOW)["lan"] == GOOD["lan"]
    assert pairing.validate_payload(dict(GOOD, tunnel=None, lan=[]), now=NOW)["tunnel"] is None
    assert pairing.validate_payload(dict(GOOD, fp="AB" * 32), now=NOW)["fp"] == "ab" * 32
    assert pairing.validate_payload(dict(GOOD, ts=NOW - 29 * 86400), now=NOW)


@pytest.mark.parametrize("patch", [
    {"v": 1},
    {"ts": NOW - 31 * 86400},
    {"ts": NOW + 2 * 86400},
    {"ts": "1760000000"},
    {"fp": "ab" * 31},
    {"fp": "zz" * 32},
    {"key": ""},
    {"lan": "https://192.168.0.5:8443"},
    {"lan": ["https://192.168.0.5:8443"] * 9},       # 超過上限
    {"tunnel": "https://evil.com"},
    {"tunnel": "https://x.trycloudflare.com.evil.com"},
    {"tunnel": "http://x.trycloudflare.com"},
    {"tunnel": "https://x.trycloudflare.com/path"},
])
def test_validate_payload_rejects(patch):
    with pytest.raises(ValueError):
        pairing.validate_payload(dict(GOOD, **patch), now=NOW)


@pytest.mark.parametrize("bad", [
    "http://192.168.0.5:8443",             # 不是 https
    "https://8.8.8.8:8443",                # 公網 IP
    "https://127.0.0.1:8443",              # loopback
    "https://198.18.0.1:8443",             # VPN/TUN (fake-ip) 位址，App 不接受
    "https://192.168.0.5:8443/evil",
    "https://192.168.0.5",
    "https://evil.com:8443",
    "https://192.168.0.5:99999",
    123,
])
def test_validate_payload_drops_bad_lan_entry(bad):
    # 單一不合規的區網位址只略過，不能讓整份位置資訊 (含通道) 作廢
    out = pairing.validate_payload(dict(GOOD, lan=[bad, "https://192.168.1.5:8443"]), now=NOW)
    assert out["lan"] == ["https://192.168.1.5:8443"]
    assert out["tunnel"] == GOOD["tunnel"]


def test_validate_payload_rejects_non_dict():
    with pytest.raises(ValueError):
        pairing.validate_payload([1, 2], now=NOW)


# ---------------------------------------------------------------- Publisher

class FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


@pytest.fixture
def capture_posts(monkeypatch):
    posts = []
    cond = threading.Condition()
    state = {"fail": 0}

    def fake_urlopen(req, timeout=None):
        assert timeout and timeout <= 30
        with cond:
            posts.append((req.full_url, req.data, req.get_method()))
            cond.notify_all()
            if state["fail"] > 0:
                state["fail"] -= 1
                raise OSError("network down")
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    def wait_for(n, timeout=5.0):
        with cond:
            assert cond.wait_for(lambda: len(posts) >= n, timeout), f"只收到 {len(posts)} 次 POST"
        return posts

    return posts, wait_for, state


def test_publisher_posts_encrypted_payload(capture_posts):
    posts, wait_for, _ = capture_posts
    info = {"name": "PC", "lan": ["https://192.168.0.5:8443"], "tunnel": None, "key": "k" * 43, "fp": "ab" * 32}
    p = pairing.Publisher(VECTOR_CODE, lambda: info)
    p.start()
    try:
        wait_for(1)
        url, body, method = posts[0]
        assert method == "POST"
        assert url == f"{pairing.NTFY}/{VECTOR_TOPIC}"
        payload = pairing.decrypt(KEY, body.decode())
        assert payload["v"] == 2 and abs(payload["ts"] - time.time()) < 60
        assert payload["key"] == info["key"]
        assert pairing.validate_payload(payload)
        deadline = time.time() + 2
        while p.ok is not True and time.time() < deadline:
            time.sleep(0.01)
        assert p.ok is True and p.last
        # notify → 立刻重發
        p.notify()
        wait_for(2)
        # 換配對碼 → 新頻道
        p.set_code("ZZZZ-ZZZZ-ZZZZ-ZZZZ")
        wait_for(3)
        assert posts[2][0].endswith(pairing.derive("ZZZZ-ZZZZ-ZZZZ-ZZZZ")[0])
    finally:
        p.stop()
        p.join(3)
    assert not p.is_alive()


def test_publisher_disabled_sends_nothing(capture_posts):
    posts, _, _ = capture_posts
    p = pairing.Publisher(VECTOR_CODE, lambda: {"name": "x"}, enabled=False)
    p.start()
    p.notify()
    time.sleep(0.2)
    p.stop()
    p.join(3)
    assert not p.is_alive()
    assert posts == []


def test_publisher_backoff_then_success(capture_posts):
    posts, wait_for, state = capture_posts
    state["fail"] = 2
    p = pairing.Publisher(VECTOR_CODE, lambda: {"name": "x"})
    p.BACKOFF = (0.05, 0.1)
    p.start()
    try:
        wait_for(3)
        deadline = time.time() + 2
        while p.ok is not True and time.time() < deadline:
            time.sleep(0.01)
        assert p.ok is True and p.error is None
    finally:
        p.stop()
        p.join(3)


def test_publisher_failure_sets_error(capture_posts):
    _, wait_for, state = capture_posts
    state["fail"] = 10 ** 6
    p = pairing.Publisher(VECTOR_CODE, lambda: {"name": "x"})
    p.BACKOFF = (60,)
    p.start()
    try:
        wait_for(1)
        deadline = time.time() + 2
        while p.ok is not False and time.time() < deadline:
            time.sleep(0.01)
        assert p.ok is False and "network down" in p.error
        assert p.status() == {"ok": False, "last": None}
    finally:
        p.stop()
        p.join(3)
    assert not p.is_alive()  # stop 會中斷退避等待


def test_publisher_rejects_oversized(capture_posts):
    posts, _, _ = capture_posts
    p = pairing.Publisher(VECTOR_CODE, lambda: {"name": "x" * 5000}, enabled=True)
    assert p.publish_once() is False
    assert posts == [] and "太大" in p.error


def test_publisher_get_info_error_is_handled(capture_posts):
    def boom():
        raise RuntimeError("boom")
    p = pairing.Publisher(VECTOR_CODE, boom)
    assert p.publish_once() is False
    assert "boom" in p.error


def test_payload_json_is_compact():
    s = pairing.encrypt(KEY, {"a": [1, 2], "b": "中"})
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(s)
    pt = AESGCM(KEY).decrypt(raw[:12], raw[12:], pairing.AAD)
    assert pt == json.dumps({"a": [1, 2], "b": "中"}, ensure_ascii=False, separators=(",", ":")).encode()


def test_publish_uses_code_from_info_snapshot(capture_posts):
    # 重設配對後 set_code 還沒跑：info 已是新金鑰，必須用新配對碼的頻道與金鑰，且不外流 _code
    posts, wait_for, _ = capture_posts
    new = pairing.new_code()
    info = {"name": "PC", "lan": [], "tunnel": None, "key": "n" * 43, "fp": "ab" * 32, "_code": new}
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(info))
    assert p.publish_once()
    url, body, _ = posts[0]
    topic, key = pairing.derive(new)
    assert url == f"{pairing.NTFY}/{topic}"
    payload = pairing.decrypt(key, body.decode())
    assert payload["key"] == "n" * 43 and "_code" not in payload
    assert p.topic == topic
    # 同一個配對碼：照常使用已推導的頻道
    info["_code"] = VECTOR_CODE
    assert p.publish_once()
    assert posts[1][0] == f"{pairing.NTFY}/{VECTOR_TOPIC}"


# ---------------------------------------------------------------- v2.1：交握加密、ice、MQTT 發布

def test_sig_encrypt_roundtrip_and_aad_separation():
    obj = {"t": "offer", "id": "0" * 16, "sdp": "v=0\r\n中文"}
    s = pairing.sig_encrypt(KEY, obj)
    assert pairing.sig_decrypt(KEY, s) == obj
    with pytest.raises(ValueError):
        pairing.decrypt(KEY, s)                  # 交握訊息不能當位置訊息
    with pytest.raises(ValueError):
        pairing.sig_decrypt(KEY, pairing.encrypt(KEY, obj))
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(s)
    assert AESGCM(KEY).decrypt(raw[:12], raw[12:], b"PocketDesk/v2/sig") == json.dumps(
        obj, ensure_ascii=False, separators=(",", ":")).encode()
    for bad in ("", "!!", base64.b64encode(b"x" * 20).decode()):
        with pytest.raises(ValueError):
            pairing.sig_decrypt(KEY, bad)


def test_mqtt_base():
    assert pairing.mqtt_base(VECTOR_TOPIC) == "pocketdesk/v2/" + VECTOR_TOPIC


ICE = [{"urls": ["stun:stun.cloudflare.com:3478", "turn:turn.cloudflare.com:3478?transport=udp",
                 "turns:turn.cloudflare.com:5349?transport=tcp"], "username": "u" * 40, "credential": "c" * 60}]


def test_validate_payload_ice():
    out = pairing.validate_payload(dict(GOOD, ice=ICE), now=NOW)
    assert out["ice"] == ICE
    assert pairing.validate_payload(dict(GOOD), now=NOW)["ice"] == []
    assert pairing.validate_payload(dict(GOOD, ice=None), now=NOW)["ice"] == []
    # 個別不合規的伺服器略過
    mixed = ICE + [{"urls": ["http://evil"]}, {"urls": []}, {"urls": ["turn:x"] * 9}, "x",
                   {"urls": ["turn:" + "a" * 600]}, {"urls": ["turn:ok"], "username": 5}]
    out = pairing.validate_payload(dict(GOOD, ice=mixed[:4]), now=NOW)
    assert out["ice"] == ICE
    assert pairing.clean_ice(mixed[4:]) == []
    assert pairing.clean_ice([{"urls": "turn:one:3478"}]) == [{"urls": ["turn:one:3478"]}]


@pytest.mark.parametrize("ice", ["turn:x", {"urls": ["turn:x"]}, [{"urls": ["turn:x"]}] * 5])
def test_validate_payload_bad_ice_dropped(ice):
    # 與 Java validatePayload 一致：ice 整欄不合規就丟掉，payload 本身仍有效
    assert pairing.validate_payload(dict(GOOD, ice=ice), now=NOW)["ice"] == []
    with pytest.raises(ValueError):
        pairing.clean_ice(ice)


INFO = {"name": "PC", "lan": ["https://192.168.0.5:8443"], "tunnel": None, "key": "k" * 43, "fp": "ab" * 32}


def test_publisher_mqtt_retained_and_ntfy(capture_posts):
    from conftest import FakeLink
    posts, _, _ = capture_posts
    link = FakeLink()
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO, ice=ICE), mqtt=link)
    assert p.publish_once() is True
    loc = "pocketdesk/v2/" + VECTOR_TOPIC + "/loc"
    topic, body, qos, retain = link.published[-1]
    assert (topic, qos, retain) == (loc, 1, True)
    payload = pairing.validate_payload(pairing.decrypt(KEY, body.decode()))
    assert payload["ice"] == ICE and payload["key"] == INFO["key"]
    assert link.broker.retained[loc] == body
    # ntfy 備援也有一份 (放得下就含 ice)
    url, nbody, _ = posts[-1]
    assert url == f"{pairing.NTFY}/{VECTOR_TOPIC}"
    assert pairing.decrypt(KEY, nbody.decode())["ice"] == ICE
    assert p.ok is True and p.channels == {"mqtt": True, "ntfy": True} and p.error is None


def test_publisher_ntfy_drops_ice_when_too_big(capture_posts):
    from conftest import FakeLink
    posts, _, _ = capture_posts
    big = [{"urls": ["turn:t%d.example:3478" % i, "turns:t%d.example:5349" % i], "username": "u" * 500,
            "credential": "c" * 500} for i in range(4)]
    link = FakeLink()
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO, ice=big), mqtt=link)
    assert p.publish_once() is True
    assert pairing.decrypt(KEY, link.published[-1][1].decode())["ice"] == big   # MQTT 不受 4096 限制
    nb = posts[-1][1]
    assert len(nb) < pairing.MAX_MESSAGE and "ice" not in pairing.decrypt(KEY, nb.decode())
    # 沒有 ice 時不帶空欄位
    p2 = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO, ice=[]), mqtt=link)
    assert p2.publish_once()
    assert "ice" not in pairing.decrypt(KEY, link.published[-1][1].decode())


def test_publisher_mqtt_waits_for_connection(capture_posts):
    from conftest import FakeLink
    posts, wait_for, _ = capture_posts
    link = FakeLink(connected=False)
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO), mqtt=link)
    link.add_on_connect(p.notify_mqtt)
    p.start()
    try:
        wait_for(1)                               # ntfy 照發
        time.sleep(0.1)
        assert link.published == [] and p.channels["mqtt"] is None and p.ok is True
        link.connect()                            # 連上 → 只補發 MQTT
        deadline = time.time() + 3
        while not link.published and time.time() < deadline:
            time.sleep(0.01)
        assert link.published[0][0].endswith("/loc") and len(posts) == 1
        assert p.channels == {"mqtt": True, "ntfy": True}
    finally:
        p.stop()
        p.join(3)
    assert not p.is_alive()


def test_publisher_mqtt_failure_retries_with_backoff(capture_posts):
    from conftest import FakeLink
    posts, wait_for, _ = capture_posts
    link = FakeLink()
    link.fail_publish = True
    link.error = "連線中斷"
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO), mqtt=link)
    p.BACKOFF = (0.05,)
    p.start()
    try:
        wait_for(1)
        deadline = time.time() + 2
        while p.channels["mqtt"] is not False and time.time() < deadline:
            time.sleep(0.01)
        assert p.ok is True and p.channels["mqtt"] is False and p.error.startswith("mqtt:")
        time.sleep(0.2)
        assert len(posts) == 1                    # 只重試失敗的 MQTT，不重打 ntfy
        link.fail_publish = False
        deadline = time.time() + 2
        while not link.published and time.time() < deadline:
            time.sleep(0.01)
        deadline = time.time() + 2
        while p.error is not None and time.time() < deadline:
            time.sleep(0.01)
        assert link.published and p.error is None and p.channels["mqtt"] is True
    finally:
        p.stop()
        p.join(3)


def test_publisher_set_code_clears_old_retained(capture_posts):
    from conftest import FakeLink
    link = FakeLink()
    info = dict(INFO)
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(info), mqtt=link)
    assert p.publish_once()
    old = "pocketdesk/v2/" + VECTOR_TOPIC + "/loc"
    assert old in link.broker.retained
    new = pairing.new_code()
    p.set_code(new)
    assert p.publish_once()
    new_loc = "pocketdesk/v2/" + pairing.derive(new)[0] + "/loc"
    assert old not in link.broker.retained and new_loc in link.broker.retained
    assert (old, b"", 1, True) in link.published
    # info 帶新配對碼 (set_code 還沒跑) 也一樣會清掉舊的
    newer = pairing.new_code()
    info["_code"] = newer
    assert p.publish_once()
    assert new_loc not in link.broker.retained
    assert "pocketdesk/v2/" + pairing.derive(newer)[0] + "/loc" in link.broker.retained


def test_publisher_keeps_request_made_during_publish(capture_posts):
    """發布途中 (ntfy 送出時) 位置又變了：新的要求不能被舊發布的成功消掉。"""
    from conftest import FakeLink
    posts, wait_for, _ = capture_posts
    link = FakeLink()
    state = {"tunnel": None}
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO, tunnel=state["tunnel"]), mqtt=link)
    orig = p._post
    first = threading.Event()

    def post(url, body):
        if not first.is_set():
            first.set()
            state["tunnel"] = "https://abc.trycloudflare.com"
            p.notify()                       # 正在發布時通道網址到了
        orig(url, body)

    p._post = post
    p.start()
    try:
        wait_for(2, timeout=3)
        deadline = time.time() + 3
        while time.time() < deadline:
            last = pairing.decrypt(KEY, link.broker.retained[next(iter(link.broker.retained))].decode())
            if last.get("tunnel"):
                break
            time.sleep(0.01)
        assert last["tunnel"] == "https://abc.trycloudflare.com"
        assert pairing.decrypt(KEY, posts[-1][1].decode())["tunnel"] == "https://abc.trycloudflare.com"
    finally:
        p.stop()
        p.join(3)


def test_publisher_restores_cleared_retained(capture_posts):
    """公開 broker 上有人清掉/蓋掉 retained 位置：主機要補發 (限速)。"""
    from conftest import FakeLink
    posts, wait_for, _ = capture_posts
    link = FakeLink()
    attacker = FakeLink(broker=link.broker)
    p = pairing.Publisher(VECTOR_CODE, lambda: dict(INFO), mqtt=link)
    p.LOC_FIX_MIN = 0.2
    loc = "pocketdesk/v2/" + VECTOR_TOPIC + "/loc"
    p.start()
    try:
        wait_for(1)
        deadline = time.time() + 2
        while loc not in link.broker.retained and time.time() < deadline:
            time.sleep(0.01)
        n = len(link.published)
        time.sleep(0.1)
        assert len(link.published) == n           # 自己的回送不會觸發補發
        attacker.publish(loc, b"", qos=1, retain=True)      # 清掉
        deadline = time.time() + 2
        while loc not in link.broker.retained and time.time() < deadline:
            time.sleep(0.01)
        assert loc in link.broker.retained
        attacker.publish(loc, b"garbage", qos=1, retain=True)   # 蓋掉
        deadline = time.time() + 2
        while link.broker.retained.get(loc) == b"garbage" and time.time() < deadline:
            time.sleep(0.01)
        body = link.broker.retained[loc]
        assert pairing.validate_payload(pairing.decrypt(KEY, body.decode()))["key"] == INFO["key"]
        assert len(posts) == 1                     # 只補 MQTT，不打 ntfy
    finally:
        p.stop()
        p.join(3)
