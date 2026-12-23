"""建置 Windows 版 PocketDesk。

步驟：產生圖示 → PyInstaller (onedir) → 冒煙測試 (--version) → 附上 cloudflared
      → dist/PocketDesk-<版本>-win64.zip → 有 Inno Setup 時另編 dist/PocketDesk-<版本>-setup.exe

用法：python packaging/build_exe.py [--skip-pyinstaller] [--no-cloudflared] [--no-zip] [--no-installer]
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
DIST = ROOT / "dist"
APP_DIR = DIST / "PocketDesk"
WORK = ROOT / "build" / "pyinstaller"
EXTRA_FILES = ("README.md", "LICENSE", "CHANGELOG.md")


def version() -> str:
    try:
        txt = (ROOT / "pocketdesk" / "__init__.py").read_text(encoding="utf-8")
        m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", txt)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "2.5.0"


def step(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


def run(cmd: list, **kw) -> None:
    print("> " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def make_icon() -> None:
    step("產生圖示")
    run([sys.executable, PACKAGING / "make_icon.py"], cwd=ROOT)


def pyinstaller() -> None:
    step("PyInstaller")
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", DIST, "--workpath", WORK, PACKAGING / "pocketdesk.spec"], cwd=ROOT)
    if not (APP_DIR / "PocketDesk.exe").exists():
        raise SystemExit("找不到 dist/PocketDesk/PocketDesk.exe，PyInstaller 可能失敗")


def smoke_test(ver: str) -> None:
    step("冒煙測試：PocketDesk.exe --version")
    exe = APP_DIR / "PocketDesk.exe"
    r = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    out = (r.stdout or "").strip()
    print(f"結束碼 {r.returncode}，輸出：{out!r}")
    if r.returncode != 0:
        raise SystemExit("--version 失敗")
    if ver not in out:
        print("警告：輸出沒有版本字串 (windowed exe 可能拿不到 stdout)，結束碼正常，繼續")


def find_cloudflared() -> Path | None:
    """先用 pocketdesk.tunnel 的搜尋，再找 PATH / Program Files / %LOCALAPPDATA%。"""
    try:
        sys.path.insert(0, str(ROOT))
        from pocketdesk.tunnel import find_cloudflared as _find
        p = _find()
        if p and Path(p).is_file():
            return Path(p)
    except Exception:
        pass
    finally:
        if sys.path and sys.path[0] == str(ROOT):
            sys.path.pop(0)
    cands = []
    w = shutil.which("cloudflared")
    if w:
        cands.append(Path(w))
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            cands.append(Path(base) / "cloudflared" / "cloudflared.exe")
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(Path(la) / "PocketDesk" / "bin" / "cloudflared.exe")
    for c in cands:
        if c.is_file():
            return c
    return None


def bundle_cloudflared() -> None:
    step("附上 cloudflared")
    src = find_cloudflared()
    if not src:
        print("找不到 cloudflared，略過 (程式第一次開外網時會自動下載)")
        return
    # 附帶的副本執行時不會再驗證：打包前一定要確認是 Cloudflare 簽章的正版
    sys.path.insert(0, str(ROOT))
    try:
        from pocketdesk.tunnel import verify_signature
        ok, signer = verify_signature(src)
    finally:
        if sys.path and sys.path[0] == str(ROOT):
            sys.path.pop(0)
    if not ok:
        raise SystemExit(f"{src} 的數位簽章驗證失敗 ({signer or '未簽章'})，拒絕打包")
    print(f"簽章：{signer}")
    dest = APP_DIR / "bin"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest / "cloudflared.exe")
    print(f"已複製 {src} → {dest / 'cloudflared.exe'}")


def copy_extras() -> None:
    for name in EXTRA_FILES:
        p = ROOT / name
        if p.is_file():
            shutil.copy2(p, APP_DIR / name)


def make_zip(ver: str) -> Path:
    step("壓縮 zip")
    out = DIST / f"PocketDesk-{ver}-win64.zip"
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(APP_DIR.rglob("*")):
            if p.is_file():
                z.write(p, Path("PocketDesk") / p.relative_to(APP_DIR))
    print(f"已產生 {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return out


def find_iscc() -> Path | None:
    w = shutil.which("ISCC") or shutil.which("iscc")
    if w:
        return Path(w)
    cands = []
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            cands.append(Path(base) / "Inno Setup 6" / "ISCC.exe")
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(Path(la) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    return next((c for c in cands if c.is_file()), None)


def make_installer(ver: str) -> Path | None:
    step("Inno Setup 安裝程式")
    iscc = find_iscc()
    if not iscc:
        print("找不到 ISCC.exe (Inno Setup 6)，略過安裝程式。安裝 Inno Setup 後重跑即可。")
        return None
    run([iscc, f"/DAppVersion={ver}", f"/DSourceDir={APP_DIR}", f"/DOutputDir={DIST}",
         PACKAGING / "installer.iss"], cwd=PACKAGING)
    out = DIST / f"PocketDesk-{ver}-setup.exe"
    print(f"已產生 {out}" if out.exists() else "警告：沒有看到預期的 setup.exe")
    return out if out.exists() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="建置 PocketDesk Windows 版")
    ap.add_argument("--skip-pyinstaller", action="store_true", help="沿用現有 dist/PocketDesk")
    ap.add_argument("--no-cloudflared", action="store_true", help="不附上 cloudflared")
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--no-installer", action="store_true")
    args = ap.parse_args(argv)

    ver = version()
    print(f"PocketDesk {ver}，Python {sys.version.split()[0]}")
    make_icon()
    if not args.skip_pyinstaller:
        pyinstaller()
    elif not (APP_DIR / "PocketDesk.exe").exists():
        raise SystemExit("--skip-pyinstaller 但 dist/PocketDesk/PocketDesk.exe 不存在")
    smoke_test(ver)
    if not args.no_cloudflared:
        bundle_cloudflared()
    copy_extras()
    if not args.no_zip:
        make_zip(ver)
    if not args.no_installer:
        make_installer(ver)
    step("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
