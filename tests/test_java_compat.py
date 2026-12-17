"""Java 相容：以 javac 編譯一個與 Android 端相同寫法的小程式
(PBKDF2WithHmacSHA256 384 bits + AES/GCM/NoPadding + updateAAD)，驗證與 Python 逐位元組互通。
沒有 javac/java 就 skip。原始碼放在 %TEMP% (純 ASCII 路徑)。"""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from pocketdesk import pairing

JAVAC = shutil.which("javac")
JAVA = shutil.which("java")
pytestmark = pytest.mark.skipif(not (JAVAC and JAVA), reason="找不到 javac/java")

JAVA_SRC = r"""
import javax.crypto.Cipher;
import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.PBEKeySpec;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.Locale;

public class PdCompat {
    static final byte[] SALT = "PocketDesk/pair/v2".getBytes(StandardCharsets.US_ASCII);
    static final byte[] AAD = "PocketDesk/v2".getBytes(StandardCharsets.US_ASCII);

    static String normalize(String c) {
        return c.replaceAll("[^A-Za-z0-9]", "").toUpperCase(Locale.ROOT);
    }

    static byte[] dk(String code) throws Exception {
        PBEKeySpec spec = new PBEKeySpec(normalize(code).toCharArray(), SALT, 200000, 384);
        return SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).getEncoded();
    }

    static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) sb.append(String.format("%02x", x & 0xff));
        return sb.toString();
    }

    static byte[] unhex(String s) {
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i++) out[i] = (byte) Integer.parseInt(s.substring(2 * i, 2 * i + 2), 16);
        return out;
    }

    static Cipher cipher(int mode, byte[] key, byte[] nonce, byte[] aad) throws Exception {
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(mode, new SecretKeySpec(key, "AES"), new GCMParameterSpec(128, nonce));
        if (aad != null) c.updateAAD(aad);
        return c;
    }

    public static void main(String[] a) throws Exception {
        byte[] d = dk(a[1]);
        byte[] key = Arrays.copyOfRange(d, 16, 48);
        switch (a[0]) {
            case "derive":
                System.out.println("pd-" + hex(Arrays.copyOfRange(d, 0, 16)));
                System.out.println(hex(key));
                break;
            case "decrypt":
            case "decrypt_noaad": {
                byte[] raw = Base64.getDecoder().decode(a[2]);
                byte[] nonce = Arrays.copyOfRange(raw, 0, 12);
                try {
                    Cipher c = cipher(Cipher.DECRYPT_MODE, key, nonce, a[0].equals("decrypt") ? AAD : null);
                    System.out.println(hex(c.doFinal(raw, 12, raw.length - 12)));
                } catch (javax.crypto.AEADBadTagException e) {
                    System.out.println("BADTAG");
                }
                break;
            }
            case "encrypt": {
                byte[] nonce = new byte[12];
                new SecureRandom().nextBytes(nonce);
                byte[] ct = cipher(Cipher.ENCRYPT_MODE, key, nonce, AAD).doFinal(unhex(a[2]));
                byte[] out = new byte[12 + ct.length];
                System.arraycopy(nonce, 0, out, 0, 12);
                System.arraycopy(ct, 0, out, 12, ct.length);
                System.out.println(Base64.getEncoder().encodeToString(out));
                break;
            }
            default:
                throw new IllegalArgumentException(a[0]);
        }
    }
}
"""


@pytest.fixture(scope="module")
def java_dir():
    d = Path(tempfile.mkdtemp(prefix="pdjava_"))
    try:
        (d / "PdCompat.java").write_text(JAVA_SRC, encoding="utf-8")
        r = subprocess.run([JAVAC, "-encoding", "UTF-8", "-d", str(d), str(d / "PdCompat.java")],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def run_java(java_dir, *args) -> list[str]:
    # 引數與輸出都只用 ASCII (hex/base64)，避開 Windows 主控台編碼問題
    r = subprocess.run([JAVA, "-cp", str(java_dir), "PdCompat", *args],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


CODES = ["ABCD-EFGH-JKLM-NPQR", " abcd efgh.jklm-npqr ", "ZZ99-2345-6789-WXYZ"]


@pytest.mark.parametrize("code", CODES)
def test_derive_matches_java(java_dir, code):
    topic, key = pairing.derive(code)
    assert run_java(java_dir, "derive", code) == [topic, key.hex()]


def test_python_encrypt_java_decrypt(java_dir):
    code = pairing.new_code()
    _, key = pairing.derive(code)
    obj = {"v": 2, "name": "我的電腦 🖥", "lan": ["https://192.168.0.5:8443"], "tunnel": None,
           "key": "k" * 43, "fp": "ab" * 32, "ts": 1760000000}
    s = pairing.encrypt(key, obj)
    out = run_java(java_dir, "decrypt", code, s)
    assert json.loads(bytes.fromhex(out[0]).decode("utf-8")) == obj
    # Java 端沒帶 AAD 必須失敗
    assert run_java(java_dir, "decrypt_noaad", code, s) == ["BADTAG"]


def test_java_encrypt_python_decrypt(java_dir):
    code = "ABCD-EFGH-JKLM-NPQR"
    _, key = pairing.derive(code)
    obj = {"t": "test", "中文": "測試", "n": [1, 2, 3]}
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    s = run_java(java_dir, "encrypt", code, data.hex())[0]
    assert pairing.decrypt(key, s) == obj
    with pytest.raises(ValueError):
        pairing.decrypt(pairing.derive("ZZZZ-ZZZZ-ZZZZ-ZZZZ")[1], s)


# ---------------------------------------------------------------- 真正的 PairCrypto.java (MQTT 交換訊息)
# 直接編譯 App 的 PairCrypto.java (純 Java，不依賴 android.*)，加一個同 package 的小驅動程式。

PAIR_CRYPTO = Path(__file__).resolve().parents[1] / "android" / "src" / "com" / "cxu" / "screenshare" / "PairCrypto.java"
SIG_AAD = b"PocketDesk/v2/sig"

DRIVER_SRC = r"""
package com.cxu.screenshare;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;

public class PdSigDriver {
    public static void main(String[] a) throws Exception {
        if (a[0].equals("iceurl")) {   // a[1] 不用，a[2] 是 hex 字串
            String u = a.length > 2 ? new String(PairCrypto.unhex(a[2]), StandardCharsets.UTF_8) : "";
            System.out.println(PairCrypto.isIceUrl(u));
            return;
        }
        byte[] key = PairCrypto.derive(a[1]).key();
        switch (a[0]) {
            case "sigenc":
                System.out.println(PairCrypto.encrypt(key, new String(PairCrypto.unhex(a[2]), StandardCharsets.UTF_8),
                        PairCrypto.SIG_AAD));
                break;
            case "sigdec":
            case "locdec":
                try {
                    String p = a[0].equals("sigdec") ? PairCrypto.decrypt(key, a[2], PairCrypto.SIG_AAD)
                            : PairCrypto.decrypt(key, a[2]);
                    System.out.println(PairCrypto.hex(p.getBytes(StandardCharsets.UTF_8)));
                } catch (GeneralSecurityException e) {
                    System.out.println("BAD");
                }
                break;
            default:
                throw new IllegalArgumentException(a[0]);
        }
    }
}
"""


@pytest.fixture(scope="module")
def sig_dir():
    d = Path(tempfile.mkdtemp(prefix="pdsig_"))
    try:
        (d / "PairCrypto.java").write_text(PAIR_CRYPTO.read_text(encoding="utf-8"), encoding="utf-8")
        (d / "PdSigDriver.java").write_text(DRIVER_SRC, encoding="utf-8")
        r = subprocess.run([JAVAC, "-encoding", "UTF-8", "-d", str(d / "out"),
                            str(d / "PairCrypto.java"), str(d / "PdSigDriver.java")],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        yield d / "out"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def run_sig(sig_dir, *args) -> str:
    r = subprocess.run([JAVA, "-cp", str(sig_dir), "com.cxu.screenshare.PdSigDriver", *args],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _ref_sig_encrypt(key: bytes, obj: dict) -> str:
    # 依 SPEC 的參考實作：base64(nonce12 || AESGCM(json, b"PocketDesk/v2/sig"))
    import base64
    import os
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, data, SIG_AAD)).decode("ascii")


def _ref_sig_decrypt(key: bytes, s: str) -> dict:
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(s)
    return json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], SIG_AAD).decode("utf-8"))


def _py_sig():
    """pairing.sig_encrypt / sig_decrypt (主機端實作)；還沒有就用參考實作"""
    enc = getattr(pairing, "sig_encrypt", None)
    dec = getattr(pairing, "sig_decrypt", None)
    return (enc or _ref_sig_encrypt), (dec or _ref_sig_decrypt)


OFFER = {"t": "offer", "id": "0123456789abcdef", "cid": "fedcba9876543210", "ts": 1764300000,
         "sdp": "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\n" + "a=x\r\n" * 200, "device": "Pixel 測試 📱"}


def test_java_sig_encrypt_python_decrypt(sig_dir):
    code = pairing.new_code()
    _, key = pairing.derive(code)
    _, sig_decrypt = _py_sig()
    data = json.dumps(OFFER, ensure_ascii=False).encode("utf-8")
    s = run_sig(sig_dir, "sigenc", code, data.hex())
    assert sig_decrypt(key, s) == OFFER
    assert _ref_sig_decrypt(key, s) == OFFER
    # 交換訊息不能被當成位置資訊 (AAD 不同)
    with pytest.raises(Exception):
        pairing.decrypt(key, s)
    # 換一組配對碼解不開
    with pytest.raises(Exception):
        sig_decrypt(pairing.derive(pairing.new_code())[1], s)


def test_python_sig_encrypt_java_decrypt(sig_dir):
    code = pairing.new_code()
    _, key = pairing.derive(code)
    sig_encrypt, _ = _py_sig()
    answer = {"t": "answer", "id": "0123456789abcdef", "sdp": "v=0\r\n中文", "type": "answer", "session": "s1"}
    s = sig_encrypt(key, answer)
    assert json.loads(bytes.fromhex(run_sig(sig_dir, "sigdec", code, s)).decode("utf-8")) == answer
    # 用位置資訊的 AAD 解交換訊息必須失敗；反過來也一樣
    assert run_sig(sig_dir, "locdec", code, s) == "BAD"
    loc = pairing.encrypt(key, {"v": 2})
    assert run_sig(sig_dir, "sigdec", code, loc) == "BAD"
    assert json.loads(bytes.fromhex(run_sig(sig_dir, "locdec", code, loc)).decode("utf-8")) == {"v": 2}
    # 竄改一個位元組
    import base64
    raw = bytearray(base64.b64decode(s))
    raw[-1] ^= 1
    assert run_sig(sig_dir, "sigdec", code, base64.b64encode(bytes(raw)).decode()) == "BAD"


@pytest.mark.skipif(not hasattr(pairing, "sig_encrypt"), reason="pairing.sig_encrypt 尚未實作")
def test_pairing_sig_functions_present_and_match_reference():
    _, key = pairing.derive(pairing.new_code())
    assert _ref_sig_decrypt(key, pairing.sig_encrypt(key, OFFER)) == OFFER
    assert pairing.sig_decrypt(key, _ref_sig_encrypt(key, OFFER)) == OFFER


@pytest.mark.parametrize("url,ok", [
    ("stun:stun.cloudflare.com:3478", True),
    ("turn:turn.cloudflare.com:3478?transport=udp", True),
    ("turns:turn.cloudflare.com:5349?transport=tcp", True),
    ("http://evil.example", False),
    ("STUN:upper.example", False),
    ("", False),
    ("turn:" + "a" * 507, True),
    ("turn:" + "a" * 508, False),
])
def test_java_ice_url_rules(sig_dir, url, ok):
    args = ["iceurl", "x"] + ([url.encode("utf-8").hex()] if url else [])
    assert run_sig(sig_dir, *args) == ("true" if ok else "false")
