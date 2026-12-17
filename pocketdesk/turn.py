"""TURN 中繼憑證：向供應商取得 TURN 憑證並快取 (到期前自動更新)。

Cloudflare Realtime TURN：
  POST https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}/credentials/generate-ice-servers
  Authorization: Bearer <token>，body {"ttl": 秒}，回應 {"iceServers": [...]}。
Open Relay (Metered.ca，免費 20 GB/月)：
  GET https://<app>.metered.live/api/v1/turn/credentials?apiKey=<key>，回應 RTCIceServer 陣列。
  憑證是長效的：視為取得後 24 小時有效，每 12 小時更新一次。
權杖 / API Key 是秘密：不記錄、不放進錯誤訊息 (也不放完整網址，因為 Metered 的網址含 API Key)。
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import tls

log = logging.getLogger(__name__)

API_URL = "https://rtc.live.cloudflare.com/v1/turn/keys/{}/credentials/generate-ice-servers"
METERED_URL = "https://{}.metered.live/api/v1/turn/credentials"
DEFAULT_TTL = 86400
TTL_RANGE = (600, 172800)
REFRESH_LEFT = 0.2           # 剩不到 20% 有效期就更新
METERED_VALID = 86400        # Metered 憑證視為 24 小時有效
METERED_REFRESH_LEFT = 0.5   # 剩一半 (12 小時) 就更新
RETRY_AFTER = 60.0           # 失敗後多久才再試 (避免每次連線都打 API)
TIMEOUT = 10.0
MAX_SERVERS = 4              # 與位置訊息 "ice" 欄位的限制一致
MAX_URLS = 8
MAX_LEN = 512
MAX_RESPONSE = 64 * 1024
KEY_ID_RE = re.compile(r"[A-Za-z0-9]{1,128}")
METERED_APP_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
METERED_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,256}")
_PORT53 = re.compile(r":53(?![0-9])")    # 瀏覽器擋 53 埠；注意不能誤刪 :5349
_API_KEY_PARAM = re.compile(r"(?i)apikey=[^&\s'\"]*")


def _clean_entry(s) -> dict | None:
    """單一 RTCIceServer → {"urls":[全部合格網址], "username"?, "credential"?}；不合格回 None。"""
    if not isinstance(s, dict):
        return None
    urls = s.get("urls")
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list):
        return None
    keep = [u for u in urls if isinstance(u, str) and 0 < len(u) <= MAX_LEN
            and u.lower().startswith(("stun:", "turn:", "turns:")) and not _PORT53.search(u)]
    if not keep:
        return None
    item = {"urls": keep}
    for k in ("username", "credential"):
        v = s.get(k)
        if v is None:
            continue
        if not isinstance(v, str) or len(v) > MAX_LEN:
            return None
        item[k] = v
    return item


def sanitize_ice(raw) -> list[dict]:
    """整理成 [{"urls":[...], "username"?, "credential"?}]，符合位置訊息的格式限制。"""
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for s in raw:
        item = _clean_entry(s)
        if item is None:
            continue
        item["urls"] = item["urls"][:MAX_URLS]
        out.append(item)
        if len(out) >= MAX_SERVERS:
            break
    return out


def _url_rank(u: str) -> int:
    """合併時保留網址的優先順序 (小的優先)：turns: 443 與 turn: 80/443 (udp/tcp) 最容易穿過防火牆。"""
    low = u.lower()
    scheme, _, rest = low.partition(":")
    host = rest.split("?", 1)[0]
    if ":" in host:
        port = host.rsplit(":", 1)[1]
    else:
        port = "5349" if scheme == "turns" else "3478"
    if scheme == "turns":
        return 0 if port == "443" else 2
    if scheme == "turn":
        return 1 if port in ("80", "443") else 3
    return 4                                  # stun


def _has_turn(ice: list[dict]) -> bool:
    return any(u.lower().startswith(("turn:", "turns:")) for s in ice for u in s["urls"])


def merge_ice(raw) -> list[dict]:
    """Metered 常把每個網址拆成一組；相同 (username, credential) 的合併成一組 (最多 MAX_URLS 個網址)，
    TURN 優先、最多 MAX_SERVERS 組，確保 turns:443 不會被截掉。"""
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    groups: dict[tuple, list[str]] = {}
    for s in raw:
        item = _clean_entry(s)
        if item is None:
            continue
        urls = groups.setdefault((item.get("username"), item.get("credential")), [])
        for u in item["urls"]:
            if u not in urls:
                urls.append(u)
    out = []
    for (user, cred), urls in groups.items():
        if len(urls) > MAX_URLS:
            order = {u: i for i, u in enumerate(urls)}
            picked = set(sorted(urls, key=lambda u: (_url_rank(u), order[u]))[:MAX_URLS])
            urls = [u for u in urls if u in picked]          # 保留原本順序
        item = {"urls": urls}
        if user is not None:
            item["username"] = user
        if cred is not None:
            item["credential"] = cred
        out.append(item)
    out.sort(key=lambda s: min(_url_rank(u) for u in s["urls"]))   # 依組內最好的網址排序：turns:443、turn :80/:443 優先，純 STUN 最後
    return out[:MAX_SERVERS]


class _TurnProvider:
    """共用的快取/退避邏輯。所有方法都可跨執行緒呼叫；get_ice/fetch 會連網 (最多 TIMEOUT 秒)，
    不要在 asyncio 執行緒直接呼叫 (用 asyncio.to_thread)，要不連網的結果用 peek()。
    兩把鎖：_lock 只保護資料、從不在連網時持有 (status/peek 不會被卡住)；_fetch_lock 讓同時只有一個請求在跑。
    子類別提供 provider / label / configured / _not_configured / _request (可覆寫 _scrub、_http_error)。"""

    provider = ""
    label = ""
    refresh_left = REFRESH_LEFT
    _not_configured = "尚未設定 TURN"

    def __init__(self, ttl: int, timeout: float = TIMEOUT, clock=time.time):
        self.ttl = ttl
        self.timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._ice: list[dict] = []
        self.expires: int | None = None      # 目前憑證到期時間 (unix 秒)
        self.state = "idle"                  # idle / ok / error
        self.error: str | None = None
        self._retry_at = 0.0

    @property
    def configured(self) -> bool:            # pragma: no cover - 子類別覆寫
        return False

    # ------------------------------------------------------------ 公開

    def peek(self) -> list[dict]:
        """目前仍有效的憑證 (不連網)；沒有就 []。"""
        with self._lock:
            return self._valid(self._clock())

    def get_ice(self) -> list[dict]:
        """快取的憑證；快到期/沒有就更新。失敗回傳上次仍有效的憑證或 []。"""
        if not self.configured:
            return []
        cached = self._cached()
        if cached is not None:
            return cached
        with self._fetch_lock:
            cached = self._cached()          # 等鎖期間別的執行緒可能已經取好了
            if cached is not None:
                return cached
            try:
                return _copy(self._do_fetch())
            except RuntimeError:
                with self._lock:
                    return self._valid(self._clock())

    def fetch(self) -> list[dict]:
        """立即向供應商取一次 (控制台「測試」用)。失敗丟 RuntimeError (訊息不含秘密)。"""
        if not self.configured:
            raise RuntimeError(self._not_configured)
        with self._fetch_lock:
            return _copy(self._do_fetch())

    def test(self) -> dict:
        """{"ok":bool, "error"?:str, "servers":int}"""
        try:
            n = len(self.fetch())
            return {"ok": True, "servers": n}
        except RuntimeError as e:
            return {"ok": False, "error": str(e), "servers": 0}

    def status(self) -> dict:
        """不連網、不等請求 (asyncio 執行緒可直接呼叫)。"""
        with self._lock:
            ok = self.state == "ok" and bool(self._valid(self._clock()))
            return {"configured": self.configured, "ok": ok,
                    "error": self.error, "expires": self.expires}

    # ------------------------------------------------------------ 內部

    def _cached(self) -> list[dict] | None:
        """還新鮮的快取，或退避期間仍有效的 (可能是 [])；需要連網更新回 None。"""
        with self._lock:
            now = self._clock()
            if self._ice and self.expires and now < self.expires - self.ttl * self.refresh_left:
                return _copy(self._ice)
            if now < self._retry_at:
                return self._valid(now)
        return None

    def _valid(self, now: float) -> list[dict]:
        """呼叫端持 _lock。"""
        if self._ice and self.expires and now < self.expires:
            return _copy(self._ice)
        return []

    def _scrub(self, msg: str) -> str:
        """把秘密從訊息中拿掉 (子類別擴充)。"""
        return msg

    def _do_fetch(self) -> list[dict]:
        """呼叫端持 _fetch_lock (不持 _lock)：連網取憑證，結果在 _lock 內寫回。失敗丟 RuntimeError。"""
        try:
            ice = self._request()
        except Exception as e:               # 任何例外都要進退避，不能讓每次連線都重打 API
            msg = str(e) if isinstance(e, RuntimeError) else f"無法取得 {self.label} 回應 ({type(e).__name__})"
            msg = self._scrub(msg)
            with self._lock:
                self.state, self.error = "error", msg
                self._retry_at = self._clock() + RETRY_AFTER
            log.warning("%s TURN 憑證取得失敗：%s", self.label, msg)
            raise RuntimeError(msg) from None
        with self._lock:
            self._ice = ice
            self.expires = int(self._clock() + self.ttl)
            self.state, self.error = "ok", None
            self._retry_at = 0.0
        log.info("已取得 %s TURN 憑證 (%d 組，%d 秒後到期)", self.label, len(ice), self.ttl)
        return ice

    def _open(self, req) -> bytes:
        """送出請求、讀回應本文。HTTP/網路錯誤轉成 RuntimeError (訊息經 _scrub，不含網址與秘密)。"""
        try:
            with urllib.request.urlopen(req, timeout=self.timeout,
                                        context=tls.client_context()) as r:
                body = r.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            code = e.code
            try:
                e.close()
            except Exception:
                pass
            raise RuntimeError(self._scrub(self._http_error(code))) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", None) or e
            raise RuntimeError(self._scrub(f"無法連線到 {self.label}：{reason}")) from None
        except http.client.HTTPException as e:   # IncompleteRead / LineTooLong / BadStatusLine 不是 OSError
            raise RuntimeError(f"{self.label} 回應不完整 ({type(e).__name__})") from None
        if len(body) > MAX_RESPONSE:
            raise RuntimeError(f"{self.label} 回應太大")
        return body

    def _http_error(self, code: int) -> str:
        return f"{self.label} 回應 HTTP {code}"

    def _request(self) -> list[dict]:        # pragma: no cover - 子類別覆寫
        raise NotImplementedError


class CloudflareTurn(_TurnProvider):
    """取得/快取 Cloudflare TURN 臨時憑證。"""

    provider = "cloudflare"
    label = "Cloudflare"
    _not_configured = "尚未設定 Cloudflare TURN 金鑰 ID 與權杖"

    def __init__(self, key_id: str, token: str, ttl: int = DEFAULT_TTL,
                 timeout: float = TIMEOUT, clock=time.time):
        super().__init__(max(TTL_RANGE[0], min(TTL_RANGE[1], int(ttl))), timeout, clock)
        self.key_id = (key_id or "").strip()
        self._token = (token or "").strip()

    def __repr__(self) -> str:               # 不顯示權杖
        return f"CloudflareTurn(key_id={self.key_id!r}, state={self.state!r})"

    @property
    def configured(self) -> bool:
        return bool(self._token) and bool(KEY_ID_RE.fullmatch(self.key_id))

    def _scrub(self, msg: str) -> str:
        return msg.replace(self._token, "***") if self._token else msg

    def _http_error(self, code: int) -> str:
        if code in (401, 403):
            return f"金鑰 ID 或權杖錯誤 (HTTP {code})"
        if code == 404:
            return "找不到此 TURN 金鑰 (HTTP 404)"
        return f"Cloudflare 回應 HTTP {code}"

    def _request(self) -> list[dict]:
        req = urllib.request.Request(
            API_URL.format(self.key_id), method="POST",
            data=json.dumps({"ttl": self.ttl}).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                     "User-Agent": "PocketDesk"})
        body = self._open(req)
        try:
            data = json.loads(body)
        except ValueError:
            raise RuntimeError("Cloudflare 回應格式錯誤") from None
        ice = sanitize_ice(data.get("iceServers") if isinstance(data, dict) else None)
        if not _has_turn(ice):
            raise RuntimeError("Cloudflare 回應中沒有可用的 TURN 伺服器")
        return ice


class MeteredTurn(_TurnProvider):
    """取得/快取 Open Relay (Metered.ca) TURN 憑證。API Key 在網址查詢字串裡，錯誤訊息一律不帶網址。"""

    provider = "metered"
    label = "Open Relay"
    refresh_left = METERED_REFRESH_LEFT
    _not_configured = "尚未設定 Open Relay 的 App 名稱與 API Key"

    def __init__(self, app: str, key: str, timeout: float = TIMEOUT, clock=time.time):
        super().__init__(METERED_VALID, timeout, clock)
        self.app = (app or "").strip().lower()
        self._key = (key or "").strip()

    def __repr__(self) -> str:               # 不顯示 API Key
        return f"MeteredTurn(app={self.app!r}, state={self.state!r})"

    @property
    def configured(self) -> bool:
        return (len(self.app) <= 63 and bool(METERED_APP_RE.fullmatch(self.app))
                and bool(METERED_KEY_RE.fullmatch(self._key)))

    def _url(self) -> str:
        return METERED_URL.format(self.app) + "?" + urllib.parse.urlencode({"apiKey": self._key})

    def _scrub(self, msg: str) -> str:
        msg = str(msg)
        if self.app:
            msg = msg.replace(self._url(), "<Open Relay API>")
            msg = msg.replace(METERED_URL.format(self.app), "<Open Relay API>")
        if self._key:
            msg = msg.replace(urllib.parse.quote(self._key, safe=""), "***").replace(self._key, "***")
        return _API_KEY_PARAM.sub("apiKey=***", msg)

    def _http_error(self, code: int) -> str:
        if code in (401, 403):
            return f"API Key 錯誤或已失效 (HTTP {code})"
        if code == 404:
            return "找不到此 App，請確認 App 名稱 (HTTP 404)"
        if code in (402, 429):
            return f"已超過 Open Relay 免費額度或請求太頻繁 (HTTP {code})"
        return f"Open Relay 回應 HTTP {code}"

    def _request(self) -> list[dict]:
        req = urllib.request.Request(self._url(), method="GET",
                                     headers={"Accept": "application/json", "User-Agent": "PocketDesk"})
        body = self._open(req)
        try:
            data = json.loads(body)
        except ValueError:
            raise RuntimeError("Open Relay 回應格式錯誤") from None
        if isinstance(data, dict) and "urls" not in data:
            # 錯誤物件，例如 {"error": "..."}：只取一小段可列印文字並去除秘密
            detail = data.get("error") or data.get("message") or ""
            detail = "".join(c for c in str(detail) if c.isprintable())[:100]
            raise RuntimeError(self._scrub("Open Relay 回應錯誤" + (f"：{detail}" if detail else "")))
        ice = merge_ice(data)
        if not _has_turn(ice):
            raise RuntimeError("Open Relay 回應中沒有可用的 TURN 伺服器")
        return ice


def _copy(ice: list[dict]) -> list[dict]:
    return [dict(s, urls=list(s["urls"])) for s in ice]
