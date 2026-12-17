"""tls：產生憑證、指紋穩定、SAN 內容、損毀/過期重發、實際 TLS 交握的指紋與釘選一致。"""
import datetime
import hashlib
import ipaddress
import socket
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pocketdesk import tls


def load(p):
    return x509.load_pem_x509_certificate(p.read_bytes())


def test_generate_cert(tmp_path):
    cert, key, fp = tls.ensure_cert(tmp_path / "certs", ["192.168.0.5", "my-pc.local"])
    assert cert.exists() and key.exists()
    assert len(fp) == 64 and fp == fp.lower() and all(c in "0123456789abcdef" for c in fp)
    c = load(cert)
    assert c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "PocketDesk"
    assert isinstance(c.public_key(), ec.EllipticCurvePublicKey)
    assert c.public_key().curve.name == "secp256r1"
    life = c.not_valid_after_utc - c.not_valid_before_utc
    assert life >= datetime.timedelta(days=3649)
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    ips = san.get_values_for_type(x509.IPAddress)
    dns = san.get_values_for_type(x509.DNSName)
    assert ipaddress.ip_address("192.168.0.5") in ips
    assert ipaddress.ip_address("127.0.0.1") in ips
    assert "localhost" in dns and "my-pc.local" in dns


def test_fingerprint_is_der_sha256(tmp_path):
    cert, _, fp = tls.ensure_cert(tmp_path, [])
    der = load(cert).public_bytes(serialization.Encoding.DER)
    assert fp == hashlib.sha256(der).hexdigest() == tls.fingerprint(cert)


def test_reuse_keeps_fingerprint(tmp_path):
    _, _, fp1 = tls.ensure_cert(tmp_path, ["192.168.0.5"])
    # 區網 IP 變了也沿用 (App 釘的是指紋)
    _, _, fp2 = tls.ensure_cert(tmp_path, ["10.0.0.7"])
    assert fp1 == fp2


def test_corrupt_cert_regenerated(tmp_path):
    cert, key, fp1 = tls.ensure_cert(tmp_path, [])
    cert.write_text("garbage", encoding="utf-8")
    _, _, fp2 = tls.ensure_cert(tmp_path, [])
    assert fp2 != fp1 and len(fp2) == 64


def test_mismatched_key_regenerated(tmp_path):
    cert, key, fp1 = tls.ensure_cert(tmp_path, [])
    other = ec.generate_private_key(ec.SECP256R1())
    key.write_bytes(other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    _, _, fp2 = tls.ensure_cert(tmp_path, [])
    assert fp2 != fp1


def test_expired_cert_regenerated(tmp_path):
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PocketDesk")])
    now = datetime.datetime.now(datetime.timezone.utc)
    old = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
           .serial_number(1).not_valid_before(now - datetime.timedelta(days=400))
           .not_valid_after(now - datetime.timedelta(days=1)).sign(k, hashes.SHA256()))
    (tmp_path / tls.CERT_NAME).write_bytes(old.public_bytes(serialization.Encoding.PEM))
    (tmp_path / tls.KEY_NAME).write_bytes(k.private_bytes(serialization.Encoding.PEM,
                                                          serialization.PrivateFormat.PKCS8,
                                                          serialization.NoEncryption()))
    old_fp = hashlib.sha256(old.public_bytes(serialization.Encoding.DER)).hexdigest()
    cert, _, fp = tls.ensure_cert(tmp_path, [])
    assert fp != old_fp
    assert load(cert).not_valid_after_utc > now + datetime.timedelta(days=3000)


def test_invalid_hosts_skipped(tmp_path):
    cert, _, _ = tls.ensure_cert(tmp_path, ["電腦.local", "", "bad host", "192.168.1.2"])
    san = load(cert).extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert ipaddress.ip_address("192.168.1.2") in san.get_values_for_type(x509.IPAddress)
    assert set(san.get_values_for_type(x509.DNSName)) == {"localhost"}


def test_server_context_handshake_matches_pin(tmp_path):
    cert, key, fp = tls.ensure_cert(tmp_path, [])
    ctx = tls.server_context(cert, key)
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))  # 臨時埠
    srv.listen(1)
    port = srv.getsockname()[1]
    err = []

    def serve():
        try:
            conn, _ = srv.accept()
            with ctx.wrap_socket(conn, server_side=True) as s:
                s.sendall(b"ok")
        except Exception as e:  # pragma: no cover
            err.append(e)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    cli = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cli.check_hostname = False
    cli.verify_mode = ssl.CERT_NONE  # 模擬 App：不靠 CA，改比對指紋
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with cli.wrap_socket(raw) as s:
            der = s.getpeercert(binary_form=True)
            assert s.recv(2) == b"ok"
    t.join(5)
    srv.close()
    assert not err
    assert hashlib.sha256(der).hexdigest() == fp


def test_client_context_verifies_and_includes_certifi(monkeypatch):
    from pocketdesk import tls as tlsmod
    ctx = tlsmod.client_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    n = len(ctx.get_ca_certs())
    import importlib.util
    if importlib.util.find_spec("certifi") is None:
        return
    # 沒有 certifi 時退回只用系統憑證庫，不丟例外
    import builtins
    real = builtins.__import__

    def no_certifi(name, *a, **k):
        if name == "certifi":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_certifi)
    plain = tlsmod.client_context()
    assert plain.verify_mode == ssl.CERT_REQUIRED
    assert len(plain.get_ca_certs()) <= n
