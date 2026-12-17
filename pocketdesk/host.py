"""Host：組裝並擁有所有元件的生命週期 (SPEC §4)。

asyncio loop 跑在自己的背景執行緒；start() 阻塞到三個 listener 都就緒。
回呼 (on_sessions_changed / on_event) 在 asyncio 執行緒觸發，接收端自行轉執行緒。
v2.1：MQTT (位置 retained + WebRTC 交握)、TURN 中繼憑證 (Cloudflare / Open Relay)、硬體 H.264 編碼器。
v2.2：記錄偵測到的區網 IP 與網卡名稱 (status.lan_detail，診斷「在家卻走備援」)。
v2.3：區網位址排除 VMware / Hyper-V / WSL 等虛擬網卡 (依網卡名稱)，lan_detail 標示 excluded。
"""
import asyncio
import dataclasses
import inspect
import ipaddress
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from aiohttp import web

from . import __version__, capture, config, mqtt, pairing, paths, tls, tunnel, webrtc, winput
from .phone_relay import PhoneRelay
from .server import Server, effective_fps

log = logging.getLogger(__name__)

START_TIMEOUT = 30.0
STOP_TIMEOUT = 10.0
HIDDEN_SETTINGS = {"access_key", "turn_pass", "cf_turn_token", "metered_key"}
TURN_KEYS = {"cf_turn_key_id", "cf_turn_token", "metered_app", "metered_key"}
TURN_CHECK = 600.0            # 秒；檢查 TURN 憑證是否更新 (更新了就重發位置)
RESTART_KEYS = {"local_port", "lan_port"}
LAN_REFRESH = 30.0            # 秒；重新偵測區網 IP (換 Wi-Fi / DHCP 換位址)
MAX_LAN = 8                   # 與 pairing.validate_payload / App 的上限一致
MAX_DETAIL = 24               # status.lan_detail 最多列幾筆
# 虛擬網卡 (手機連不到)：依網卡名稱排除；預設路由那張即使名稱符合也保留。
# 不排除 "Wi-Fi Direct Virtual Adapter" (行動熱點，手機可能正連著它)；Tailscale 用 100.64/10 本來就不算私有網段。
VIRTUAL_IFACE_RE = re.compile(
    r"vmware|vmnet|virtualbox|vbox|wsl|docker|npcap|loopback|host-only", re.I)
# Hyper-V：外部交換器會把真正的 Wi-Fi/乙太網路包成 "Hyper-V Virtual Ethernet Adapter" (Windows 上 ifaddr 只給這個描述，
# 看不出是 Default Switch 還是外部交換器)。Default Switch / WSL 用 172.16/12 的內部網段，所以只排除這個網段的；
# 192.168 / 10 開頭的通常是外部交換器上的真實區網位址，要保留 (即使它不是預設路由，例如開了全通道 VPN)。
HYPERV_IFACE_RE = re.compile(r"hyper-v|vethernet", re.I)
HYPERV_INTERNAL_NET = ipaddress.ip_network("172.16.0.0/12")


def _is_private(ip: str) -> bool:
    """只認 RFC1918 三個網段，與 App 端規則一致 (198.18/15 這類 VPN/TUN 位址 App 不接受)。"""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and any(a in n for n in pairing._PRIVATE_NETS)


def is_virtual_iface(name: str, ip: str | None = None) -> bool:
    """名稱像虛擬網卡。Hyper-V 網卡給了 ip 時，只有 172.16/12 (Default Switch / WSL) 才算虛擬。"""
    if not name:
        return False
    if VIRTUAL_IFACE_RE.search(name):
        return True
    if not HYPERV_IFACE_RE.search(name):
        return False
    if ip is None:
        return True
    try:
        return ipaddress.ip_address(ip) in HYPERV_INTERNAL_NET
    except ValueError:
        return True


def _default_route_ip() -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # 不會真的送出封包，只用來取得預設路由的本機 IP
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _host_ips() -> list[str]:
    try:
        return [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        return []


def lan_ips() -> list[str]:
    """本機的區網 IPv4 (只取私有網段)；預設路由那張網卡排第一，其他虛擬網卡的位址排除。
    排除後一個都不剩 (例如沒有預設路由的離線區網) 就退回包含被排除的位址，至少讓手機試試看。"""
    ips = []
    ip = _default_route_ip()
    if ip and _is_private(ip):
        ips.append(ip)
    names = {}
    for a_ip, name in _adapter_ips():
        names.setdefault(a_ip, name)
    skipped = []
    for ip in _host_ips():
        if ip in ips or ip in skipped or not _is_private(ip):
            continue
        if is_virtual_iface(names.get(ip, ""), ip):
            skipped.append(ip)
            continue
        ips.append(ip)
    if not ips:
        ips = skipped
    return ips[:MAX_LAN]


def _adapter_ips() -> list[tuple[str, str]]:
    """(IP, 網卡名稱)；不含 loopback / 169.254 / fe80 / 多播。用 ifaddr (aioice 的相依套件，已內含)。"""
    out = []
    try:
        import ifaddr
        adapters = ifaddr.get_adapters()
    except Exception:
        log.debug("列舉網卡失敗", exc_info=True)
        return out
    for ad in adapters:
        name = str(getattr(ad, "nice_name", "") or getattr(ad, "name", "") or "")[:80]
        for ip in getattr(ad, "ips", None) or []:
            raw = ip.ip[0] if isinstance(ip.ip, tuple) else ip.ip
            try:
                a = ipaddress.ip_address(str(raw).split("%")[0])
            except ValueError:
                continue
            if a.is_loopback or a.is_link_local or a.is_multicast or a.is_unspecified:
                continue
            out.append((str(a), name))
    return out


def lan_detail(lan: list[str]) -> list[dict]:
    """控制台的網卡清單：先列區網網址用的 IP (lan=True)，再列其他介面 (Tailscale、VPN、公網 IPv6…)。
    {"ip","iface","lan"}；iface 是網卡名稱。私有位址但因虛擬網卡被排除的加 "excluded": "virtual"。"""
    found = _adapter_ips()
    names = {}
    for ip, name in found:
        names.setdefault(ip, name)
    out = [{"ip": ip, "iface": names.get(ip, ""), "lan": True} for ip in lan]
    seen = set(lan)
    for ip, name in found:
        if ip not in seen:
            seen.add(ip)
            d = {"ip": ip, "iface": name, "lan": False}
            if _is_private(ip) and is_virtual_iface(name, ip):
                d["excluded"] = "virtual"
            out.append(d)
    return out[:MAX_DETAIL]


def _detail_text(detail: list[dict]) -> str:
    return "、".join(f"{d['ip']} ({d['iface'] or '?'}){' [區網]' if d.get('lan') else ''}"
                    f"{' [排除:虛擬網卡]' if d.get('excluded') else ''}" for d in detail) or "無"


def _create_shortcut() -> None:
    """在桌面建立 PocketDesk 捷徑 (WScript.Shell)；參數用環境變數傳，避免字串注入。"""
    if getattr(sys, "frozen", False):
        target, args = sys.executable, ""
    else:
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        target = exe if os.path.exists(exe) else sys.executable
        args = "-m pocketdesk"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # 打包版 exe 本身就有圖示；開發版用 packaging/pocketdesk.ico
    icon = Path(sys.executable) if getattr(sys, "frozen", False) else Path(root, "packaging", "pocketdesk.ico")
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
              "[IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'PocketDesk 隨身桌面.lnk'));"
              "$s.TargetPath=$env:PD_TARGET;$s.Arguments=$env:PD_ARGS;$s.WorkingDirectory=$env:PD_DIR;"
              "if($env:PD_ICON){$s.IconLocation=$env:PD_ICON};$s.Save()")
    env = dict(os.environ, PD_TARGET=target, PD_ARGS=args, PD_DIR=root,
               PD_ICON=str(icon) if icon.exists() else "")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                   check=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _open_folder(path) -> None:
    os.startfile(str(path))  # noqa: S606 — 只開我們自己的資料夾


class Host:
    LOCAL_TRIES = config.LOCAL_PORT_TRIES
    LAN_TRIES = config.LAN_PORT_TRIES
    LAN_HOST = "0.0.0.0"          # 測試可改成 127.0.0.1

    def __init__(self, store, *, offline: bool = False, lan_only: bool | None = None):
        self.store = store
        self.offline = offline
        self.lan_only = lan_only
        self.on_sessions_changed = None
        self.on_event = None
        self.on_quit = None           # app.py 填入：控制台「結束」
        self.on_restart = None        # app.py 填入：控制台「重新啟動」
        self.open_browser = webbrowser.open
        self.admin_actions = {
            "open_logs": lambda: _open_folder(paths.log_dir()),
            "open_downloads": lambda: _open_folder(paths.downloads_dir()),
            "create_shortcut": _create_shortcut,
            "quit": lambda: self.on_quit and self.on_quit(),
            "restart": lambda: self.on_restart and self.on_restart(),
        }
        self.restart_required = False
        self.local_port = self.tunnel_port = self.lan_port = None
        self.lan_urls: list[str] = []
        self.lan_detail: list[dict] = []      # 偵測到的 IP 與網卡名稱 (控制台顯示)
        self.fingerprint = ""
        self.tunnel_url = None
        self.grabber = self.controller = self.server = self.relay = None
        self.audio_hub = None
        self.publisher = self.tunnel = None
        self.mqtt = self.signaler = None
        self.turn = None
        self._turn_sel = None             # 目前 self.turn 對應的 _turn_choice (換了供應商/金鑰才重建)
        self._turn_task = None
        self._turn_published = None       # 位置訊息裡 TURN 憑證的到期時間 (有變就重發)
        self._loop = None
        self._thread = None
        self._ready = threading.Event()
        self._start_error = None
        self._runners = []
        self._lock = threading.RLock()
        self._started = False
        self._stopped = False
        self._phone_online = False
        self._monitors = (0.0, [])
        self._cloudflared = (0.0, None)
        self._boot_ports = (None, None)
        self._lan_ips: list[str] = []
        self._lan_task = None

    # ------------------------------------------------------------ 可覆寫的工廠 (測試換成假的)

    def _make_audio_hub(self):
        """電腦聲音擷取 (v2.4)；測試可覆寫。真正開始錄音要等有觀看端開喇叭。"""
        from .audio import AudioHub
        return AudioHub()

    def _make_grabber(self, s):
        preset = config.QUALITY_PRESETS[s.quality]
        kw = {"monitor": s.monitor, "fps": effective_fps(s), "max_width": preset["max_width"]}
        if "max_height" in inspect.signature(capture.FrameGrabber).parameters:
            kw["max_height"] = preset.get("max_height")
        return capture.FrameGrabber(**kw)

    def _make_controller(self):
        return winput.Controller(get_monitor=lambda: self.grabber.monitor)

    def _make_publisher(self, s):
        return pairing.Publisher(s.pair_code, self._location, enabled=not self.offline, mqtt=self.mqtt)

    def _make_mqtt(self):
        """離線模式不連 broker。測試可覆寫成假的 link。"""
        return None if self.offline else mqtt.MqttLink()

    @staticmethod
    def _turn_choice(s):
        """選 TURN 供應商：Cloudflare 有設定就優先，其次 Open Relay (Metered)，都沒有回 None。"""
        key_id = getattr(s, "cf_turn_key_id", "") or ""
        token = getattr(s, "cf_turn_token", "") or ""
        if key_id and token:
            return "cloudflare", key_id, token
        app = getattr(s, "metered_app", "") or ""
        key = getattr(s, "metered_key", "") or ""
        if app and key:
            return "metered", app, key
        return None

    def _make_turn(self, s):
        choice = self._turn_choice(s)
        if choice is None:
            return None
        try:
            from . import turn
        except ImportError:
            log.warning("缺少 turn 模組，略過 TURN 中繼")
            return None
        name, a, b = choice
        if name == "cloudflare":
            return turn.CloudflareTurn(a, b)
        return turn.MeteredTurn(a, b)

    def _install_encoder(self):
        tune = getattr(webrtc, "tune_ice", None)
        if tune is not None:
            tune()                       # 虛擬網卡不再讓每次交握多等 5 秒
        fn = getattr(webrtc, "install_encoder", None)
        if fn is None:
            return None
        try:
            return fn()
        except Exception:
            log.exception("偵測硬體編碼器失敗，使用 aiortc 預設")
            return None

    def _make_tunnel(self):
        # 回呼帶上來源：已停掉的舊 Tunnel 晚到的網址/狀態要丟掉
        t = None

        def on_url(url):
            self._on_tunnel_url(url, t)

        def on_state(state):
            self._on_tunnel_state(state, t)

        t = tunnel.Tunnel(self.tunnel_port, on_url, on_state)
        return t

    # ------------------------------------------------------------ 啟動

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        self._thread = threading.Thread(target=self._run, name="PocketDeskHost", daemon=True)
        self._thread.start()
        if not self._ready.wait(START_TIMEOUT):
            raise RuntimeError("主機啟動逾時")
        if self._start_error is not None:
            self._thread.join(5)
            raise self._start_error

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            try:
                loop.run_until_complete(self._astart())
            except BaseException as e:
                log.exception("主機啟動失敗")
                self._start_error = e if isinstance(e, Exception) else RuntimeError(str(e))
                try:
                    loop.run_until_complete(self._astop())
                except Exception:
                    log.exception("啟動失敗後清理出錯")
                self._stop_threads()
                return
            finally:
                self._ready.set()
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    async def _astart(self):
        s = self.store.settings
        self._boot_ports = (s.local_port, s.lan_port)
        ips = await asyncio.to_thread(lan_ips)
        detail = await asyncio.to_thread(lan_detail, ips)
        cert, key, self.fingerprint = await asyncio.to_thread(tls.ensure_cert, paths.cert_dir(), ips)
        ctx = tls.server_context(cert, key)

        self.grabber = self._make_grabber(s)
        self.grabber.start()
        self.controller = self._make_controller()
        self.controller.enabled = s.allow_control
        await asyncio.to_thread(self._install_encoder)     # 開編碼器測試要一點時間，不卡 loop
        self._apply_quality(s)
        self.turn = self._make_turn(s)
        self._turn_sel = self._turn_choice(s)
        self.relay = PhoneRelay(on_change=self._on_phone_change)
        self.audio_hub = self._make_audio_hub()
        self.server = Server(store=self.store, grabber=self.grabber, controller=self.controller,
                             relay=self.relay, get_status=self.status,
                             on_sessions_changed=self._sessions_changed, on_event=self._emit,
                             admin_actions=self.admin_actions, get_ice=self._turn_ice,
                             turn_test=self.turn_test, audio_hub=self.audio_hub)
        self.grabber.on_new_frame = self.server.notify_frame

        await self._start_listeners(s, ctx)
        self._set_lan_ips(ips)
        self.lan_detail = detail
        log.info("本機 %d / 通道 %d / 區網 %d (HTTPS)", self.local_port, self.tunnel_port, self.lan_port)
        log.info("偵測到的網卡位址：%s", _detail_text(detail))

        await asyncio.to_thread(self._sync_autostart)
        self.store.subscribe(self._on_settings)
        self.mqtt = self._make_mqtt()
        self.publisher = await asyncio.to_thread(self._make_publisher, s)   # derive 很慢，不卡 loop
        if self.mqtt is not None:
            self.signaler = mqtt.Signaler(self.mqtt, self._mqtt_offer)
            self.signaler.enabled = self._want_internet(s)
            await asyncio.to_thread(self.signaler.set_code, s.pair_code)
            self.mqtt.add_on_connect(self.publisher.notify_mqtt)    # 重新連上就補發 retained 位置
            self.mqtt.start()
        self.publisher.start()
        self._apply_tunnel(s)
        self._lan_task = asyncio.ensure_future(self._lan_loop())
        self._turn_task = asyncio.ensure_future(self._turn_loop())

    def _set_lan_ips(self, ips) -> bool:
        """更新區網網址；有變回傳 True。listener 綁 0.0.0.0、憑證以指紋釘選，不必重綁。"""
        ips = list(ips)[:MAX_LAN]
        if ips == self._lan_ips and self.lan_urls:
            return False
        changed = ips != self._lan_ips
        self._lan_ips = ips
        self.lan_urls = [f"https://{ip}:{self.lan_port}" for ip in ips]
        return changed

    async def refresh_lan(self) -> bool:
        """重新偵測區網 IP；有變就更新並重新發布位置。"""
        try:
            ips = await asyncio.to_thread(lan_ips)
            detail = await asyncio.to_thread(lan_detail, list(ips)[:MAX_LAN])
        except Exception:
            log.debug("偵測區網 IP 失敗", exc_info=True)
            return False
        if detail != self.lan_detail:
            self.lan_detail = detail
            log.info("偵測到的網卡位址：%s", _detail_text(detail))
        if not self._set_lan_ips(ips):
            return False
        log.info("區網位址改變：%s", ", ".join(ips) or "無")
        if self.publisher:
            self.publisher.notify()
        return True

    async def _lan_loop(self):
        while True:
            await asyncio.sleep(LAN_REFRESH)
            await self.refresh_lan()

    def _sync_autostart(self):
        """安裝程式/使用者可能直接改了 Run 機碼：以登錄檔為準同步 settings.autostart (只讀登錄檔)。"""
        try:
            from . import autostart
            on = autostart.is_enabled()
            if on != self.store.settings.autostart:
                self.store.update(autostart=on)
        except Exception:
            log.warning("同步開機自動啟動狀態失敗", exc_info=True)

    async def _bind(self, app, host, port, ssl_context=None):
        runner = web.AppRunner(app, access_log=None)    # access log 會記到 ?key=，關掉
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port, ssl_context=ssl_context).start()
        except BaseException:
            await runner.cleanup()
            raise
        return runner

    async def _start_listeners(self, s, ctx):
        # local + tunnel (local+1) 一起換埠
        for p in range(s.local_port, min(s.local_port + self.LOCAL_TRIES, 65535)):
            try:
                local = await self._bind(self.server.local_app(), "127.0.0.1", p)
            except OSError:
                continue
            try:
                tun = await self._bind(self.server.remote_app(via="tunnel"), "127.0.0.1", p + 1)
            except OSError:
                await local.cleanup()
                continue
            self._runners += [local, tun]
            self.local_port, self.tunnel_port = p, p + 1
            break
        else:
            raise RuntimeError(f"找不到可用的本機埠 ({s.local_port}~{s.local_port + self.LOCAL_TRIES - 1})")
        for p in range(s.lan_port, min(s.lan_port + self.LAN_TRIES, 65536)):
            if p in (self.local_port, self.tunnel_port):
                continue
            try:
                lan = await self._bind(self.server.remote_app(via="lan"), self.LAN_HOST, p, ctx)
            except OSError:
                continue
            self._runners.append(lan)
            self.lan_port = p
            break
        else:
            raise RuntimeError(f"找不到可用的區網埠 ({s.lan_port}~{s.lan_port + self.LAN_TRIES - 1})")

    # ------------------------------------------------------------ 位置資訊 / 通道

    def _location(self) -> dict:
        """給 Publisher：v / ts 由 Publisher 自己加。_code 與 key 取自同一份設定快照，
        Publisher 據此確認用的是對應的配對碼加密 (重設配對時不會把新金鑰發到舊頻道)。"""
        s = self.store.settings
        tunnel_url = self.tunnel_url if self.tunnel is not None else None
        info = {"name": s.device_name, "lan": list(self.lan_urls)[:MAX_LAN], "tunnel": tunnel_url,
                "key": s.access_key, "fp": self.fingerprint, "_code": s.pair_code}
        t = self.turn
        ice = self._turn_ice()           # Publisher 執行緒：可能連網更新憑證
        if ice:
            try:
                info["ice"] = pairing.clean_ice(ice[:pairing.MAX_ICE])
            except ValueError:
                pass
        self._turn_published = getattr(t, "expires", None) if ice else None
        return info

    def _want_internet(self, s) -> bool:
        internet = s.internet if self.lan_only is None else not self.lan_only
        return internet and not self.offline

    def _want_tunnel(self, s) -> bool:
        return self._want_internet(s)

    # ------------------------------------------------------------ MQTT 交握 / TURN

    def _mqtt_offer(self, sdp, device, cid):
        """Signaler (MQTT 執行緒) 呼叫：把 handle_offer 排到 asyncio loop，回傳 Future (不等待)。"""
        loop, server = self._loop, self.server
        if self._stopped or server is None or loop is None or loop.is_closed() or not loop.is_running():
            return None
        return asyncio.run_coroutine_threadsafe(
            server.handle_offer(sdp, device, ip="mqtt", via="mqtt", cid=cid), loop)

    def _turn_ice(self) -> list:
        """TURN 中繼憑證 (可能連網；不要在 asyncio 執行緒直接呼叫)。關掉外網時不提供。"""
        t = self.turn
        if t is None or not self._want_internet(self.store.settings):
            return []
        try:
            return list(t.get_ice() or [])
        except Exception:
            log.exception("取得 TURN 憑證失敗")
            return []

    async def _turn_loop(self):
        """啟動時先取一次憑證；之後定期檢查，憑證更新了 (到期時間變了) 就重發位置。"""
        while True:
            t = self.turn
            if t is not None and self._want_internet(self.store.settings):
                await asyncio.to_thread(self._turn_ice)
                exp = getattr(t, "expires", None)
                if t is self.turn and exp and exp != self._turn_published and self.publisher:
                    self.publisher.notify()
            await asyncio.sleep(TURN_CHECK)

    def turn_test(self) -> dict:
        """控制台「測試」：用目前設定實際向使用中的供應商取一次憑證 (在執行緒呼叫)。"""
        s = self.store.settings
        t = self._make_turn(s)
        if t is None:
            return {"ok": False, "error": "尚未設定 TURN 中繼 (Open Relay 或 Cloudflare)", "servers": 0}
        test = getattr(t, "test", None)
        if test is not None:
            res = test()
        else:
            n = len(t.get_ice() or [])
            res = {"ok": n > 0, "servers": n} if n else {"ok": False, "error": t.error or "失敗", "servers": 0}
        if res.get("ok"):
            with self._lock:                 # 跟 _on_settings 的切換互斥：測試期間設定被改/移除就不採用
                adopt = self._make_turn_key(s) == self._make_turn_key(self.store.settings)
                if adopt:
                    self.turn = t            # 剛取得的新憑證直接用，並重發位置
                    self._turn_sel = self._turn_choice(s)
            if adopt and self.publisher:
                self.publisher.notify()
        return res

    @staticmethod
    def _make_turn_key(s):
        return tuple(getattr(s, k, "") for k in sorted(TURN_KEYS))

    def _turn_status(self) -> dict:
        """provider：使用中的供應商；saved：各供應商是否已存好金鑰 (控制台判斷「留空表示不變更」用，不含金鑰本身)。"""
        s = self.store.settings
        saved = {"cloudflare": bool(getattr(s, "cf_turn_key_id", "") and getattr(s, "cf_turn_token", "")),
                 "metered": bool(getattr(s, "metered_app", "") and getattr(s, "metered_key", ""))}
        t = self.turn
        if t is None:
            return {"configured": False, "ok": False, "error": None, "expires": None,
                    "provider": None, "saved": saved}
        provider = getattr(t, "provider", None) or None
        st = getattr(t, "status", None)
        if callable(st):
            try:
                d = st()
                return {"configured": bool(d.get("configured")), "ok": bool(d.get("ok")),
                        "error": d.get("error"), "expires": d.get("expires"),
                        "provider": provider, "saved": saved}
            except Exception:
                log.debug("TURN 狀態讀取失敗", exc_info=True)
        exp = getattr(t, "expires", None)
        return {"configured": True, "ok": bool(exp and exp > time.time()),
                "error": getattr(t, "error", None), "expires": exp, "provider": provider, "saved": saved}

    def _apply_quality(self, s):
        preset = config.QUALITY_PRESETS[s.quality]
        try:
            webrtc.apply_quality(preset, s.fps)
        except TypeError:        # 舊版 apply_quality(preset)
            webrtc.apply_quality(preset)

    def _apply_tunnel(self, s):
        with self._lock:
            if self._stopped:
                return
            want = self._want_tunnel(s)
            if want and self.tunnel is None:
                self.tunnel = self._make_tunnel()
                self.tunnel.start()
            elif not want and self.tunnel is not None:
                t, self.tunnel = self.tunnel, None
                t.stop()
                self.tunnel_url = None
                if self.publisher:
                    self.publisher.notify()

    def _on_tunnel_url(self, url, src=None):
        with self._lock:
            if src is not None and src is not self.tunnel:
                return      # 已停用/換掉的 Tunnel
            self.tunnel_url = url
        log.info("外網通道：%s", url or "中斷")
        if self.publisher:
            self.publisher.notify()

    def _on_tunnel_state(self, state, src=None):
        if src is not None and src is not self.tunnel:
            return
        if state.startswith("error:"):
            self._emit("外網通道異常", state[6:])

    # ------------------------------------------------------------ 回呼

    def _emit(self, title, message):
        if self.on_event:
            try:
                self.on_event(title, message)
            except Exception:
                log.exception("on_event 失敗")

    def _sessions_changed(self, sessions):
        if self.on_sessions_changed:
            try:
                self.on_sessions_changed(sessions)
            except Exception:
                log.exception("on_sessions_changed 失敗")

    def _on_phone_change(self, info):
        online = bool(info.get("online"))
        was, self._phone_online = self._phone_online, online
        if online and not was:
            self._emit("手機開始分享畫面", f"{info.get('name') or '手機'} · 經由{info.get('via', '')}")
            if self.relay.viewer_count == 0 and not self.offline:
                # 沒有人在看 → 自動在電腦上開觀看頁
                url = self.phone_viewer_url()
                threading.Thread(target=self._open, args=(url,), daemon=True).start()

    def _open(self, url):
        try:
            self.open_browser(url)
        except Exception:
            log.exception("無法開啟瀏覽器")

    def _on_settings(self, s, changed):
        """ConfigStore 訂閱：可能在任何執行緒被呼叫。"""
        if self._stopped or self.grabber is None:
            return
        try:
            if "monitor" in changed:
                self.grabber.set_monitor(s.monitor)
            if changed & {"fps", "quality"}:
                self.grabber.set_fps(effective_fps(s))     # fps 0 = 跟隨畫質
                self._apply_quality(s)
            if "quality" in changed:
                preset = config.QUALITY_PRESETS[s.quality]
                if hasattr(self.grabber, "set_max_size"):
                    self.grabber.set_max_size(preset["max_width"], preset.get("max_height"))
                else:
                    self.grabber.set_max_width(preset["max_width"])
            if "share_audio" in changed and self.server is not None:
                self.server.sync_audio()
            if "allow_control" in changed:
                self.controller.enabled = s.allow_control
                if not s.allow_control:
                    self.controller.release_all()
            if "internet" in changed:
                self._apply_tunnel(s)
                if self.signaler is not None:
                    self.signaler.enabled = self._want_internet(s)
                if self.publisher:
                    self.publisher.notify()       # ice 欄位跟著外網開關
            with self._lock:                  # 跟 turn_test 的採用互斥
                swap = bool(changed & TURN_KEYS) and self._turn_choice(s) != self._turn_sel
                if swap:
                    # 只有使用中的供應商或其金鑰變了才重建 (Cloudflare 優先時改 Open Relay 設定不影響)
                    self.turn = self._make_turn(s)
                    self._turn_sel = self._turn_choice(s)
                    self._turn_published = None
            if swap:
                if self.turn is None and self.publisher:
                    self.publisher.notify()       # 移除 TURN：位置訊息拿掉 ice
                elif self.turn is not None:
                    self._call_in_loop(self._refresh_turn, wait=False)
            if "autostart" in changed:
                from . import autostart
                try:
                    autostart.set_enabled(s.autostart)
                except OSError as e:
                    self._emit("無法設定開機自動啟動", str(e))
            if changed & {"pair_code", "access_key"}:
                if "pair_code" in changed and self.signaler is not None:
                    # 先同步停掉舊金鑰的交握 (set_code 要在執行緒跑 PBKDF2，期間舊配對碼的 offer 不能再進來)
                    try:
                        self.signaler.stop()
                    except Exception:
                        log.exception("停止 MQTT 交握失敗")
                if self.publisher or self.signaler:
                    # derive (PBKDF2) 約 0.2 秒，另開執行緒做，不卡 asyncio loop；set_code 會自行喚醒重發
                    threading.Thread(target=self._set_code, args=(s.pair_code,),
                                     name="set_code", daemon=True).start()
                self._call_in_loop(lambda: self.server.kick(None), wait=False)
            elif "device_name" in changed and self.publisher:
                self.publisher.notify()
            if changed & RESTART_KEYS:
                self.restart_required = (s.local_port, s.lan_port) != self._boot_ports
        except Exception:
            log.exception("套用設定失敗")

    def _set_code(self, code):
        for obj in (self.publisher, self.signaler):
            if obj is not None:
                try:
                    obj.set_code(code)
                except Exception:
                    log.exception("套用新配對碼失敗")

    async def _refresh_turn(self):
        t = self.turn
        if t is None:
            return
        await asyncio.to_thread(self._turn_ice)
        if t is self.turn and self.publisher:
            self.publisher.notify()

    def _call_in_loop(self, make_coro, wait=True, timeout=5.0):
        """在 asyncio 執行緒執行 coroutine；已在該執行緒就排程，不等待 (避免死結)。"""
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return None
        if threading.current_thread() is self._thread:
            return loop.create_task(make_coro())
        fut = asyncio.run_coroutine_threadsafe(make_coro(), loop)
        if wait:
            try:
                return fut.result(timeout)
            except Exception:
                log.exception("loop 工作失敗")
        return None

    # ------------------------------------------------------------ 公開介面

    def status(self) -> dict:
        s = self.store.settings
        sessions = []
        if self.server is not None:
            for _ in range(3):
                try:
                    sessions = [x.to_dict() for x in list(self.server.sessions.values())]
                    break
                except RuntimeError:      # 其他執行緒正在改 dict，重試
                    continue
        pub = self.publisher
        phone = dict(self.relay.info) if self.relay else {"online": False}
        if self.relay:
            phone["viewers"] = self.relay.viewer_count
        return {
            "version": __version__,
            "name": s.device_name,
            "pair_code": s.pair_code,
            "lan_urls": list(self.lan_urls),
            "lan_detail": [dict(d) for d in self.lan_detail],
            "tunnel": {"state": self.tunnel.state if self.tunnel else "disabled", "url": self.tunnel_url},
            "fingerprint": self.fingerprint,
            "publish": {"ok": getattr(pub, "ok", None), "last": getattr(pub, "last", None),
                        "error": getattr(pub, "error", None), "enabled": not self.offline,
                        "channels": dict(getattr(pub, "channels", None) or {})},
            "mqtt": self._mqtt_status(),
            "turn": self._turn_status(),
            "sessions": sessions,
            "phone": phone,
            "monitors": self._monitor_list(),
            "settings": {k: v for k, v in dataclasses.asdict(s).items() if k not in HIDDEN_SETTINGS},
            "restart_required": self.restart_required,
            "cloudflared": self._find_cloudflared(),
            "ports": {"local": self.local_port, "tunnel": self.tunnel_port, "lan": self.lan_port},
            "offline": self.offline,
        }

    def _mqtt_status(self) -> dict:
        m = self.mqtt
        if m is None:
            return {"enabled": False, "ok": None, "error": None}
        st = m.status()
        sig = self.signaler
        return {"enabled": True, "ok": st.get("ok"), "error": st.get("error"),
                "signaling": bool(sig is not None and sig.enabled)}

    def _monitor_list(self):
        ts, mons = self._monitors
        if time.monotonic() - ts > 10 or not mons:
            try:
                mons = capture.list_monitors()
            except Exception:
                log.exception("list_monitors 失敗")
            self._monitors = (time.monotonic(), mons)
        return mons

    def _find_cloudflared(self):
        ts, path = self._cloudflared
        if time.monotonic() - ts > 60:
            try:
                path = tunnel.find_cloudflared()
            except Exception:
                path = None
            self._cloudflared = (time.monotonic(), path)
        return path

    def _port(self):
        return self.local_port or self.store.settings.local_port

    def admin_url(self) -> str:
        return f"http://127.0.0.1:{self._port()}/admin#k={self.store.settings.access_key}"

    def phone_viewer_url(self) -> str:
        return f"http://127.0.0.1:{self._port()}/phone#k={self.store.settings.access_key}"

    def kick(self, session_id: str | None) -> None:
        if self.server is not None:
            self._call_in_loop(lambda: self.server.kick(session_id))

    def reset_pairing(self) -> None:
        self.store.reset_pairing()     # 訂閱回呼會換 Publisher 的碼並踢掉所有連線

    # ------------------------------------------------------------ 關閉

    async def _astop(self):
        for name in ("_lan_task", "_turn_task"):
            task = getattr(self, name)
            if task is not None:
                task.cancel()
                setattr(self, name, None)
        if self.server is not None:
            try:
                await self.server.close()
            except Exception:
                log.exception("server.close 失敗")
        for r in reversed(self._runners):
            try:
                await r.cleanup()
            except Exception:
                log.exception("listener 關閉失敗")
        self._runners.clear()

    def _stop_threads(self):
        with self._lock:
            t, self.tunnel = self.tunnel, None
        for name, obj in (("tunnel", t), ("publisher", self.publisher), ("signaler", self.signaler),
                          ("mqtt", self.mqtt), ("grabber", self.grabber)):
            if obj is not None:
                try:
                    obj.stop()
                except Exception:
                    log.exception("停止 %s 失敗", name)
        if self.controller is not None:
            try:
                self.controller.release_all()
            except Exception:
                log.exception("release_all 失敗")

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        log.info("主機關閉中")
        hub = getattr(self, "audio_hub", None)
        if hub is not None:
            hub.close()
        loop = self._loop
        in_loop = threading.current_thread() is self._thread
        with self._lock:
            t, self.tunnel = self.tunnel, None
        if t is not None:
            t.stop()
        if self.publisher is not None:
            self.publisher.stop()
        if loop is not None and not loop.is_closed() and loop.is_running():
            if in_loop:
                # 在 loop 執行緒裡不能等待自己，排程後讓 loop 自行結束
                task = loop.create_task(self._astop())
                task.add_done_callback(lambda _: loop.stop())
            else:
                fut = asyncio.run_coroutine_threadsafe(self._astop(), loop)
                try:
                    fut.result(STOP_TIMEOUT)
                except Exception:
                    log.exception("關閉 listener 失敗")
                loop.call_soon_threadsafe(loop.stop)
                if self._thread is not None:
                    self._thread.join(STOP_TIMEOUT)
        self._stop_threads()
