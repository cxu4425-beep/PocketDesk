# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 規格檔：onedir、無主控台視窗 (windowed)、名稱 PocketDesk、含 pocketdesk/web/*
# 用法：python packaging/build_exe.py   (或 python -m PyInstaller --noconfirm packaging/pocketdesk.spec)
import os
import re
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))
PKG = os.path.join(ROOT, "pocketdesk")
BUILD = os.path.join(ROOT, "build")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.makedirs(BUILD, exist_ok=True)


def _version():
    try:
        with open(os.path.join(PKG, "__init__.py"), encoding="utf-8") as f:
            m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", f.read())
        if m:
            return m.group(1)
    except OSError:
        pass
    return "2.4.1"


VERSION = _version()

# 進入點：pocketdesk/__main__.py 用相對匯入，不能直接當腳本，產生一個小 launcher
LAUNCHER = os.path.join(BUILD, "pocketdesk_launcher.py")
with open(LAUNCHER, "w", encoding="utf-8") as f:
    f.write("import sys\nfrom pocketdesk.app import main\n\nsys.exit(main())\n")


def _subs(pkg, skip=("test", "tests", "testing")):
    """收集子模組 (略過測試)；套件沒裝就略過。"""
    try:
        return collect_submodules(pkg, filter=lambda n: not any(p in skip for p in n.split(".")))
    except Exception:
        return []


def _try(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception:
        return []


hiddenimports = [
    "pystray._win32",
    "PIL._tkinter_finder",
    "comtypes.stream",
    "comtypes.client",
    "comtypes.gen",
    "cryptography.hazmat.primitives.ciphers.aead",
    "cryptography.hazmat.primitives.kdf.pbkdf2",
    "cryptography.hazmat.primitives.asymmetric.ec",
    "cryptography.x509",
    "tkinter",
    # v2.1：MQTT 交握 (broker.emqx.io:8883 TLS) 與 TURN 憑證 (Cloudflare / Open Relay)
    "pocketdesk.mqtt",
    "pocketdesk.turn",
    "paho.mqtt.client",
    "ssl",
    # v2.2：H.264 WebSocket 串流 (/api/stream/ws) 的獨立編碼器 (PyAV + numpy)
    "pocketdesk.h264",
    "av.codec.context",
    "av.video.frame",
    "av.packet",
]
# pocketdesk 內有延遲匯入 (例如 host、tray、overlay)，全部收進來
hiddenimports += _subs("pocketdesk")
# dns 不整包收：aioice 只用到 dns.message/zone 等，整包會把 dns.query → httpx/anyio/h2 一起拉進來
for _pkg in ("aiortc", "aioice", "av", "pylibsrtp", "pyee", "dxcam", "comtypes",
             "aiohttp", "multidict", "yarl", "qrcode", "mss", "ifaddr", "google_crc32c", "paho",
             "soundcard", "cffi"):
    hiddenimports += _subs(_pkg)

# TLS 憑證：mqtt.py / turn.py 用 tls.client_context() = ssl.create_default_context() (Windows 上讀系統
# ROOT/CA 憑證存放區) 再載入 certifi 的 cacert.pem，所以 certifi 的資料檔一定要收進來。
datas = [(os.path.join(PKG, "web"), os.path.join("pocketdesk", "web"))]
# soundcard 用 cffi 讀自己附的 *.py.h 標頭檔 (v2.4 電腦聲音)，資料檔一定要收
for _pkg in ("aiortc", "aioice", "certifi", "soundcard"):
    datas += _try(collect_data_files, _pkg)

binaries = []
for _pkg in ("av", "pylibsrtp", "google_crc32c", "cv2"):
    binaries += _try(collect_dynamic_libs, _pkg)

excludes = [
    "pytest", "_pytest", "pytest_asyncio", "PyInstaller",
    "matplotlib", "scipy", "pandas", "IPython", "jupyter_client", "notebook",
    # 只是選用匯入 (yarl→pydantic、numpy→yaml/psutil、dns.query→httpx…)，執行時用不到
    "pydantic", "pydantic_core", "httpx", "httpcore", "h2", "hpack", "hyperframe", "anyio", "sniffio",
    "trio", "aioquic", "pygments", "yaml", "rich", "dotenv", "click", "psutil", "charset_normalizer",
    "setuptools", "pkg_resources", "numpy.f2py",
]

# Windows 檔案版本資訊
_vt = tuple((list(map(int, re.findall(r"\d+", VERSION)[:4])) + [0, 0, 0, 0])[:4])
VERSION_FILE = os.path.join(BUILD, "pocketdesk_version.txt")
with open(VERSION_FILE, "w", encoding="utf-8") as f:
    f.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={_vt}, prodvers={_vt}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040404B0', [
      StringStruct('CompanyName', 'PocketDesk'),
      StringStruct('FileDescription', 'PocketDesk 隨身桌面'),
      StringStruct('FileVersion', '{VERSION}'),
      StringStruct('InternalName', 'PocketDesk'),
      StringStruct('LegalCopyright', 'MIT License'),
      StringStruct('OriginalFilename', 'PocketDesk.exe'),
      StringStruct('ProductName', 'PocketDesk 隨身桌面'),
      StringStruct('ProductVersion', '{VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [0x0404, 1200])])
  ]
)
""")

ICON = os.path.join(SPECPATH, "pocketdesk.ico")

a = Analysis(
    [LAUNCHER],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
# OpenCV 的 ffmpeg 影片 I/O 外掛 (~30MB)：只用 imencode/resize/cvtColor，不需要
a.binaries = [b for b in a.binaries if not os.path.basename(b[0]).lower().startswith("opencv_videoio_ffmpeg")]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PocketDesk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=ICON if os.path.exists(ICON) else None,
    version=VERSION_FILE,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="PocketDesk",
)
