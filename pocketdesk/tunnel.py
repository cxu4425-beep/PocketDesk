"""外網通道：用 Cloudflare 免費快速通道 (cloudflared) 把 tunnel listener 開放到外網。

找不到 cloudflared 會自動下載到 bin_dir()，並驗證 Authenticode 數位簽章 (簽署者須為 Cloudflare)。
cloudflared 行程掛在 Job Object 上：主機當掉時跟著結束，不會留下孤兒行程。
"""
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from . import __version__, paths

log = logging.getLogger(__name__)

DOWNLOAD_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
EXE_NAME = "cloudflared.exe"
MIN_SIZE = 10 * 1024 * 1024
MAX_SIZE = 300 * 1024 * 1024
RESTART_DELAY = 10
DOWNLOAD_RETRY = (60, 300, 900)
_URL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com\b")
SIGNER = "Cloudflare, Inc."     # cloudflared.exe 的 Authenticode 簽署者 (完全相符才算)
_ERR_RE = re.compile(r"\bERR\b|\berror\b|\bfailed\b|level=error", re.IGNORECASE)


# ---------------------------------------------------------------- 尋找 / 下載

def find_cloudflared() -> str | None:
    """依序找：PATH、Program Files (x86)、Program Files、打包附帶的 bin\\、bin_dir()。"""
    cands = [shutil.which("cloudflared")]
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            cands.append(os.path.join(base, "cloudflared", EXE_NAME))
    cands += [r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
              r"C:\Program Files\cloudflared\cloudflared.exe"]
    if getattr(sys, "frozen", False):
        cands.append(str(Path(sys.executable).resolve().parent / "bin" / EXE_NAME))
    try:
        cands.append(str(paths.bin_dir() / EXE_NAME))
    except OSError:
        pass
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def download_cloudflared(dest_dir: Path, progress=None, halt: threading.Event | None = None) -> Path:
    """下載到 .part，檢查 (MZ 檔頭、大小、Cloudflare 數位簽章) 通過才改名。
    progress(done, total|None)；halt 被設定就中止。失敗丟 RuntimeError。"""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / EXE_NAME
    # 每次用不同的暫存檔名：兩個 Tunnel 同時下載也不會互相截斷
    part = dest_dir / f"{EXE_NAME}.{uuid.uuid4().hex[:8]}.part"
    req = urllib.request.Request(DOWNLOAD_URL, headers={"User-Agent": f"PocketDesk/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp, open(part, "wb") as f:
            total = resp.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None
            if total is not None and total > MAX_SIZE:
                raise RuntimeError("檔案大小異常")
            done = 0
            while True:
                if halt is not None and halt.is_set():
                    raise RuntimeError("已取消下載")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if done > MAX_SIZE:
                    raise RuntimeError("檔案大小異常")
                if progress:
                    try:
                        progress(done, total)
                    except Exception:
                        pass
        if total is not None and done != total:
            raise RuntimeError("下載不完整")
        if done < MIN_SIZE:
            raise RuntimeError("檔案太小，不是 cloudflared")
        with open(part, "rb") as f:
            if f.read(2) != b"MZ":
                raise RuntimeError("不是 Windows 執行檔")
        ok, signer = verify_signature(part)
        if not ok:
            raise RuntimeError(f"數位簽章驗證失敗 ({signer or '未簽章'})")
        os.replace(part, final)
    except Exception as e:
        try:
            part.unlink()
        except OSError:
            pass
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"下載 cloudflared 失敗：{e}") from e
    log.info("已下載 cloudflared 到 %s", final)
    return final


# ---------------------------------------------------------------- Authenticode 簽章

def verify_signature(path: Path) -> tuple[bool, str | None]:
    """WinVerifyTrust 驗證簽章鏈，並確認簽署者正是 Cloudflare, Inc.。回傳 (ok, 簽署者)。
    非 Windows 回 (True, None)。"""
    if sys.platform != "win32":
        return True, None
    try:
        signer = _winverifytrust(str(path))
    except Exception as e:
        log.warning("簽章驗證失敗：%s", e)
        return False, None
    return signer_ok(signer), signer


def signer_ok(signer: str | None) -> bool:
    """只接受完全相符的簽署者；"Cloudflare Tools Ltd" 之類名稱相近的憑證不算。"""
    return signer is not None and signer.strip() == SIGNER


def _winverifytrust(path: str) -> str | None:
    import ctypes
    import uuid
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pcwszFilePath", wintypes.LPCWSTR),
                    ("hFile", wintypes.HANDLE), ("pgKnownSubject", ctypes.POINTER(GUID))]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pPolicyCallbackData", ctypes.c_void_p),
                    ("pSIPClientData", ctypes.c_void_p), ("dwUIChoice", wintypes.DWORD),
                    ("fdwRevocationChecks", wintypes.DWORD), ("dwUnionChoice", wintypes.DWORD),
                    ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)), ("dwStateAction", wintypes.DWORD),
                    ("hWVTStateData", wintypes.HANDLE), ("pwszURLReference", wintypes.LPWSTR),
                    ("dwProvFlags", wintypes.DWORD), ("dwUIContext", wintypes.DWORD),
                    ("pSignatureSettings", ctypes.c_void_p)]

    u = uuid.UUID("{00AAC56B-CD44-11d0-8CC2-00C04FC295EE}")  # WINTRUST_ACTION_GENERIC_VERIFY_V2
    action = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:]))
    fi = WINTRUST_FILE_INFO(ctypes.sizeof(WINTRUST_FILE_INFO), path, None, None)
    wd = WINTRUST_DATA()
    wd.cbStruct = ctypes.sizeof(WINTRUST_DATA)
    wd.dwUIChoice = 2            # WTD_UI_NONE
    wd.fdwRevocationChecks = 0   # WTD_REVOKE_NONE
    wd.dwUnionChoice = 1         # WTD_CHOICE_FILE
    wd.pFile = ctypes.pointer(fi)
    wd.dwStateAction = 1         # WTD_STATEACTION_VERIFY
    wd.dwProvFlags = 0x1000      # WTD_CACHE_ONLY_URL_RETRIEVAL (不連網)

    wintrust = ctypes.WinDLL("wintrust")
    crypt32 = ctypes.WinDLL("crypt32")
    wintrust.WinVerifyTrust.restype = ctypes.c_long
    wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.c_void_p]
    wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    wintrust.WTHelperProvDataFromStateData.argtypes = [wintypes.HANDLE]
    wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    wintrust.WTHelperGetProvCertFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    crypt32.CertGetNameStringW.restype = wintypes.DWORD
    crypt32.CertGetNameStringW.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                           ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]

    status = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(wd))
    try:
        if status != 0:
            return None
        prov = wintrust.WTHelperProvDataFromStateData(wd.hWVTStateData)
        sgnr = wintrust.WTHelperGetProvSignerFromChain(prov, 0, False, 0) if prov else None
        pcert = wintrust.WTHelperGetProvCertFromChain(sgnr, 0) if sgnr else None
        if not pcert:
            return None
        # CRYPT_PROVIDER_CERT { DWORD cbStruct; PCCERT_CONTEXT pCert; ... }
        cert_ctx = ctypes.cast(pcert, ctypes.POINTER(ctypes.c_void_p))[1]
        buf = ctypes.create_unicode_buffer(256)
        crypt32.CertGetNameStringW(cert_ctx, 4, 0, None, buf, 256)  # CERT_NAME_SIMPLE_DISPLAY_TYPE
        return buf.value or None
    finally:
        wd.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(wd))


# ---------------------------------------------------------------- Job Object

_job = None
_job_lock = threading.Lock()


def _assign_job(proc: subprocess.Popen) -> None:
    """把子行程掛到 KILL_ON_JOB_CLOSE 的 Job：本程式結束 (含當掉) 時系統會一併結束它。"""
    global _job
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        with _job_lock:
            if _job is None:
                job = k32.CreateJobObjectW(None, None)
                if not job:
                    raise OSError(ctypes.get_last_error(), "CreateJobObject")
                info = EXTENDED()
                info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                    raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
                _job = job  # 刻意不關閉：程式結束時由系統關閉 → 子行程一併結束
            if not k32.AssignProcessToJobObject(_job, int(proc._handle)):
                raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
    except Exception as e:
        log.warning("無法設定 Job Object (主機當掉時 cloudflared 可能殘留)：%s", e)


# ---------------------------------------------------------------- Tunnel

class Tunnel(threading.Thread):
    """執行 cloudflared 快速通道；斷掉會自動重開。
    每次取得 (新的) 網址呼叫 on_url(url)，行程結束時呼叫 on_url(None)。"""

    def __init__(self, port: int, on_url: Callable[[str | None], None],
                 on_state: Callable[[str], None] | None = None):
        super().__init__(daemon=True, name="Tunnel")
        self.port = port
        self.on_url = on_url
        self.on_state = on_state
        self.state = "starting"
        self.url: str | None = None
        self.exe: str | None = None
        self.proc: subprocess.Popen | None = None
        self._halt = threading.Event()
        self._plock = threading.Lock()

    # 測試可覆寫
    def _command(self, exe: str) -> list[str]:
        # --protocol http2：QUIC (UDP) 在部分網路每 20~30 秒逾時斷線，改走 TCP 較穩
        return [exe, "tunnel", "--no-autoupdate", "--protocol", "http2",
                "--url", f"http://127.0.0.1:{self.port}"]

    def _set_state(self, state: str) -> None:
        if state == self.state:
            return
        self.state = state
        log.info("外網通道狀態：%s", state)
        if self.on_state:
            try:
                self.on_state(state)
            except Exception:
                log.exception("on_state 回呼失敗")

    def _set_url(self, url: str | None) -> None:
        self.url = url
        try:
            self.on_url(url)
        except Exception:
            log.exception("on_url 回呼失敗")

    def _ensure_exe(self) -> str | None:
        tries = 0
        while not self._halt.is_set():
            exe = find_cloudflared()
            if exe:
                return exe
            self._set_state("downloading")
            try:
                return str(download_cloudflared(paths.bin_dir(), halt=self._halt))
            except Exception as e:
                if self._halt.is_set():
                    return None     # 已停用外網：不要再報錯
                log.warning("%s", e)
                self._set_state("error:無法下載 cloudflared")
                self._halt.wait(DOWNLOAD_RETRY[min(tries, len(DOWNLOAD_RETRY) - 1)])
                tries += 1
        return None

    def run(self) -> None:
        try:
            self._set_state("starting")
            self.exe = self._ensure_exe()
            while self.exe and not self._halt.is_set():
                self._run_once(self.exe)
                if self._halt.is_set():
                    break
                if self.url is not None:
                    self._set_url(None)
                self._set_state("reconnecting")
                log.warning("外網通道中斷，%d 秒後重新建立…", RESTART_DELAY)
                self._halt.wait(RESTART_DELAY)
        except Exception as e:
            log.exception("外網通道執行緒錯誤")
            self._set_state(f"error:{e}")
            return
        self._set_state("stopped")

    def _run_once(self, exe: str) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            with self._plock:
                if self._halt.is_set():
                    return
                self.proc = subprocess.Popen(
                    self._command(exe), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                    creationflags=flags)
        except OSError as e:
            self._set_state(f"error:無法啟動 cloudflared ({e.strerror or e})")
            return
        _assign_job(self.proc)
        proc = self.proc
        found = False
        last = ""
        for line in proc.stderr:
            line = line.rstrip()
            if not line:
                continue
            last = line
            # 錯誤要寫進日誌 (預設 INFO 等級)，疑難排解才看得到原因
            log.log(logging.WARNING if _ERR_RE.search(line) else logging.DEBUG, "cloudflared: %s", line)
            low = line.lower()
            if not found:
                for m in _URL_RE.finditer(line):
                    if m.group(1) != "api":  # 錯誤訊息裡的 api.trycloudflare.com 不是我們的網址
                        found = True
                        self._set_url(m.group(0))
                        self._set_state("connected")
                        break
            elif "registered tunnel connection" in low:
                self._set_state("connected")
            elif "retrying connection" in low or "connection terminated" in low:
                self._set_state("reconnecting")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if not self._halt.is_set():
            log.warning("cloudflared 已結束 (代碼 %s)%s", proc.returncode, f"：{last}" if last else "")

    def stop(self) -> None:
        self._halt.set()
        with self._plock:
            proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            except OSError:
                pass
