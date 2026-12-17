"""區網 HTTPS 用的自簽憑證。

App 不靠 CA，而是以加密位置資訊裡的 SHA-256 指紋釘選 (pin) 驗證，所以憑證要「穩定」：
已存在、可讀、金鑰相符且未過期就沿用 (指紋不變，App 不必重新配對)。區網 IP 變了也不重發。
"""
import datetime
import hashlib
import ipaddress
import logging
import os
import re
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

log = logging.getLogger(__name__)

CERT_NAME = "lan.crt"
KEY_NAME = "lan.key"
VALID_DAYS = 3650
RENEW_MARGIN = datetime.timedelta(days=7)  # 快過期才重發
_DNS_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def client_context() -> ssl.SSLContext:
    """連外 (broker.emqx.io、Cloudflare) 用的 TLS：系統憑證庫，再補上 certifi 的根憑證
    (很久沒更新的 Windows 可能缺少新的根憑證)。"""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def fingerprint(cert_path: Path) -> str:
    """DER 的 SHA-256，小寫 hex 無冒號。"""
    cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def _san(hosts: list[str]) -> list[x509.GeneralName]:
    names: list[x509.GeneralName] = []
    seen = set()
    for h in list(hosts or []) + ["127.0.0.1", "localhost"]:
        h = (h or "").strip()
        if not h or h.lower() in seen:
            continue
        seen.add(h.lower())
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(h)))
            continue
        except ValueError:
            pass
        if _DNS_RE.match(h):
            names.append(x509.DNSName(h.lower()))
        else:
            log.warning("略過不合法的憑證主機名稱：%r", h)
    return names


def _existing_ok(cert_path: Path, key_path: Path) -> bool:
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        return False
    pub = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if cert.public_key().public_bytes(*pub) != key.public_key().public_bytes(*pub):
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    return cert.not_valid_before_utc <= now + datetime.timedelta(days=1) \
        and cert.not_valid_after_utc > now + RENEW_MARGIN


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _generate(cert_path: Path, key_path: Path, hosts: list[str]) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PocketDesk")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(_san(hosts)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                     key_encipherment=False, data_encipherment=False,
                                     key_agreement=True, key_cert_sign=False, crl_sign=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_atomic(key_path, key.private_bytes(serialization.Encoding.PEM,
                                              serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    _write_atomic(cert_path, cert.public_bytes(serialization.Encoding.PEM))


def ensure_cert(directory: Path, hosts: list[str]) -> tuple[Path, Path, str]:
    """EC P-256 自簽，CN="PocketDesk"，SAN = hosts + 127.0.0.1 + localhost，有效 10 年。
    回傳 (cert, key, fingerprint_hex)。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = directory / CERT_NAME, directory / KEY_NAME
    if not _existing_ok(cert_path, key_path):
        log.info("產生新的區網憑證 (App 需要重新取得位置資訊)")
        _generate(cert_path, key_path, hosts)
    return cert_path, key_path, fingerprint(cert_path)


def server_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    return ctx
