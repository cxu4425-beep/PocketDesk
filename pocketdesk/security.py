"""驗證相關的小工具：暴力嘗試限制、金鑰比對、client IP、Origin 檢查 (防 CSWSH)。"""
import hmac
import ipaddress
import threading
import time
from collections import deque
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


class RateLimiter:
    """同一 IP 在 window 秒內失敗 max_failures 次 → 封鎖 block 秒。執行緒安全。"""

    MAX_TRACKED = 10_000  # 避免大量偽造來源把記憶體吃光

    def __init__(self, max_failures=10, window=300.0, block=900.0, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.block = block
        self.clock = clock
        self._lock = threading.Lock()
        self._fails: dict[str, deque] = {}
        self._blocked: dict[str, float] = {}
        self._ops = 0

    def is_blocked(self, ip: str) -> bool:
        with self._lock:
            until = self._blocked.get(ip)
            if until is None:
                return False
            if self.clock() >= until:
                del self._blocked[ip]
                return False
            return True

    def fail(self, ip: str) -> None:
        with self._lock:
            now = self.clock()
            q = self._fails.get(ip)
            if q is None:
                if len(self._fails) >= self.MAX_TRACKED:
                    self._purge(now, force=True)
                q = self._fails[ip] = deque()
            q.append(now)
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.max_failures:
                self._blocked[ip] = now + self.block
                del self._fails[ip]
            self._ops += 1
            if self._ops % 256 == 0:
                self._purge(now)

    def success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)

    def _purge(self, now: float, force: bool = False) -> None:
        # 清掉過期紀錄 (呼叫端已持鎖)
        for ip in [ip for ip, q in self._fails.items() if not q or now - q[-1] > self.window]:
            del self._fails[ip]
        for ip in [ip for ip, until in self._blocked.items() if now >= until]:
            del self._blocked[ip]
        if force and len(self._fails) >= self.MAX_TRACKED:
            # 還是太多：丟掉最舊的一半
            oldest = sorted(self._fails, key=lambda k: self._fails[k][-1])
            for ip in oldest[: len(oldest) // 2]:
                del self._fails[ip]


def check_key(provided: str | None, expected: str) -> bool:
    """常數時間比對；None/空/非字串 → False。先轉 bytes，非 ASCII 也不會丟例外 (不會變 500)。"""
    try:
        if not isinstance(provided, str) or not provided or not isinstance(expected, str) or not expected:
            return False
        return hmac.compare_digest(provided.encode("utf-8", "surrogatepass"),
                                   expected.encode("utf-8", "surrogatepass"))
    except Exception:
        return False


def client_ip(request, trust_cf: bool) -> str:
    """通道 listener 才採信 CF-Connecting-IP (且必須是合法 IP)；否則用連線來源。"""
    if trust_cf:
        cf = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf:
            try:
                return str(ipaddress.ip_address(cf))
            except ValueError:
                pass
    return request.remote or "unknown"


def _split_host(hostport: str) -> tuple[str, int | None]:
    """'Host:8443' / '[::1]:8000' / 'host' → (小寫 host, port 或 None)；格式錯丟 ValueError。"""
    hp = hostport.strip()
    if not hp:
        raise ValueError("empty host")
    if hp.startswith("["):
        end = hp.index("]")
        host, rest = hp[1:end], hp[end + 1:]
        if rest and not rest.startswith(":"):
            raise ValueError("bad host")
        port = rest[1:] if rest else ""
    elif hp.count(":") == 1:
        host, port = hp.split(":")
    elif ":" in hp:
        host, port = hp, ""  # 沒加括號的 IPv6
    else:
        host, port = hp, ""
    if not host:
        raise ValueError("empty host")
    if port:
        if not port.isdigit():
            raise ValueError("bad port")
        p = int(port)
        if not 0 < p < 65536:
            raise ValueError("bad port")
        return host.lower().rstrip("."), p
    return host.lower().rstrip("."), None


def origin_ok(request) -> bool:
    """無 Origin (原生 App) → True；有 Origin 時其 host:port 必須等於請求的 Host。"""
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    try:
        o = urlsplit(origin.strip())
        scheme = o.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not o.hostname or o.path not in ("", "/") \
                or o.username or o.password or o.query or o.fragment:
            return False
        default = _DEFAULT_PORTS[scheme]
        o_host = o.hostname.lower().rstrip(".")
        o_port = o.port or default
        h_host, h_port = _split_host(request.headers.get("Host") or request.host or "")
        # Host header 不帶 scheme，省略埠時以 Origin 的 scheme 預設埠比較
        return o_host == h_host and o_port == (h_port or default)
    except Exception:
        return False
