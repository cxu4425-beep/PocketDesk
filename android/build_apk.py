"""
不用 Android Studio / Gradle，直接用 Android SDK 工具編譯 APK。

需求: JDK (javac/keytool) + Android SDK 的 build-tools 與 platforms
用法: python build_apk.py [--version-code 10] [--version-name 2.5.1]
      → 產生 <repo>/dist/PocketDesk-<版本>.apk
簽章金鑰: 環境變數 PD_KEYSTORE (預設 %LOCALAPPDATA%/PocketDesk-signing/release.keystore，
          不放在專案資料夾：專案在共用磁碟上，任何能讀的人都能拿它簽出「更新版」)
keystore 密碼: 環境變數 PD_KS_PASS；沒設定時在終端機詢問 (輸入時不顯示，沒有預設值)
"""
import argparse
import getpass
import glob
import os
import shutil
import subprocess
import sys
import zipfile

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(ROOT, "dist")
# Android 工具不支援中文路徑，所以在 TEMP 底下的英文資料夾編譯
BUILD = os.path.join(os.environ.get("TEMP", "C:\\Temp"), "pocketdesk_apk_build")
LEGACY_KEYSTORE = os.path.join(HERE, "release.keystore")   # 舊位置 (專案資料夾內)，不再自動使用
DEFAULT_KEYSTORE = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                                "PocketDesk-signing", "release.keystore")
LEGACY_PASSWORDS = {"screenshare"}   # 舊版寫在原始碼裡的密碼，等於公開
KS_PASS = ""
MIN_SDK, TARGET_SDK = "26", "35"
VERSION_CODE, VERSION_NAME = "10", "2.5.1"


def find_sdk():
    for p in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
              os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk")):
        if p and os.path.isdir(os.path.join(p, "build-tools")):
            return p
    sys.exit("找不到 Android SDK")


def latest(path):
    items = sorted(os.listdir(path), key=lambda v: [int(x) if x.isdigit() else 0 for x in v.replace("-", ".").split(".")])
    return os.path.join(path, items[-1])


def ask_password(keystore):
    """在終端機詢問密碼 (不顯示、不儲存)，先用 keytool 驗證，免得編譯完才發現打錯。"""
    for left in (2, 1, 0):
        pw = getpass.getpass("keystore 密碼 (輸入時畫面不會顯示任何字，打完按 Enter): ")
        if pw and subprocess.run(["keytool", "-list", "-keystore", keystore, "-storepass:env", "PD_KS_PASS_RUN"],
                                 env=dict(os.environ, PD_KS_PASS_RUN=pw), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return pw
        print(f"密碼不對，還可以再試 {left} 次" if left else "密碼不對")
    sys.exit("沒有編譯：keystore 密碼錯誤")


def resolve_signing():
    """決定 keystore 路徑與密碼；不安全的設定直接拒絕建置 (保留同一把金鑰，更新才能覆蓋安裝)。"""
    global KS_PASS
    KS_PASS = os.environ.get("PD_KS_PASS") or ""
    ks = os.path.abspath(os.environ.get("PD_KEYSTORE") or DEFAULT_KEYSTORE)
    if not KS_PASS and sys.stdin.isatty() and sys.stdout.isatty() and os.path.exists(ks):
        KS_PASS = ask_password(ks)
    if not KS_PASS:
        sys.exit("請先設定環境變數 PD_KS_PASS (keystore 密碼)，見 docs/BUILDING.md §6")
    if KS_PASS in LEGACY_PASSWORDS:
        print("警告: PD_KS_PASS 仍是舊版公開的預設密碼，請用 keytool -storepasswd 改掉 (見 docs/BUILDING.md §6)")
    explicit = os.environ.get("PD_KEYSTORE")
    keystore = os.path.abspath(explicit or DEFAULT_KEYSTORE)
    if not explicit and not os.path.exists(keystore) and os.path.exists(LEGACY_KEYSTORE):
        sys.exit("簽章金鑰還在專案資料夾 (android\\release.keystore)。請把它移到專案外\n"
                 f"  (預設 {DEFAULT_KEYSTORE}) 並改密碼，或用 PD_KEYSTORE 指定位置。\n"
                 "  不要直接產生新的金鑰：換金鑰後已安裝的 App 無法覆蓋更新。")
    if os.path.normcase(keystore).startswith(os.path.normcase(ROOT + os.sep)):
        print("警告: keystore 在專案資料夾內 (共用磁碟上的人都讀得到)，請移到專案外")
    return keystore


def run(*cmd):
    print(">", os.path.basename(cmd[0]), *cmd[1:3], "...")
    # keystore 密碼經由環境變數傳給 keytool/apksigner，不出現在命令列 (行程列表看得到)
    env = dict(os.environ, PD_KS_PASS_RUN=KS_PASS)
    subprocess.run(cmd, check=True, env=env)


def make_icons(res_dir):
    """畫一個簡單的圖示：藍底 + 螢幕 + 手機。"""
    for name, size in (("mdpi", 48), ("hdpi", 72), ("xhdpi", 96), ("xxhdpi", 144), ("xxxhdpi", 192)):
        S = 512
        img = np.zeros((S, S, 4), np.uint8)
        # 圓角方形
        mask = np.zeros((S, S), np.uint8)
        r = 110
        cv2.rectangle(mask, (r, 0), (S - r, S), 255, -1)
        cv2.rectangle(mask, (0, r), (S, S - r), 255, -1)
        for cx, cy in ((r, r), (S - r, r), (r, S - r), (S - r, S - r)):
            cv2.circle(mask, (cx, cy), r, 255, -1, cv2.LINE_AA)
        img[:, :, :3] = (246, 124, 47)
        img[:, :, 3] = mask
        white = (255, 255, 255, 255)
        cv2.rectangle(img, (95, 130), (390, 330), white, 22, cv2.LINE_AA)     # 螢幕
        cv2.rectangle(img, (205, 345), (280, 385), white, -1)                  # 支架
        cv2.rectangle(img, (165, 380), (320, 400), white, -1)
        cv2.rectangle(img, (330, 215), (430, 410), (246, 124, 47, 255), -1)   # 手機外框留白
        cv2.rectangle(img, (345, 230), (415, 395), white, 14, cv2.LINE_AA)    # 手機
        cv2.circle(img, (380, 375), 8, white, -1, cv2.LINE_AA)
        out = cv2.resize(img, (size, size), interpolation=cv2.INTER_AREA)
        d = os.path.join(res_dir, f"mipmap-{name}")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "ic_launcher.png"), "wb") as f:  # cv2.imwrite 不支援中文路徑
            f.write(cv2.imencode(".png", out)[1].tobytes())


def main(argv=None):
    ap = argparse.ArgumentParser(description="編譯 PocketDesk Android APK")
    ap.add_argument("--version-code", default=VERSION_CODE)
    ap.add_argument("--version-name", default=VERSION_NAME)
    args = ap.parse_args(argv)
    if not args.version_code.isdigit() or int(args.version_code) < 1:
        sys.exit("--version-code 必須是正整數")
    if not args.version_name or any(c in args.version_name for c in '\\/:*?"<>| '):
        sys.exit("--version-name 含有不合法的字元")
    out_apk = os.path.join(DIST, f"PocketDesk-{args.version_name}.apk")
    ks_path = resolve_signing()
    print("keystore   :", ks_path)

    sdk = find_sdk()
    bt = latest(os.path.join(sdk, "build-tools"))
    android_jar = os.path.join(latest(os.path.join(sdk, "platforms")), "android.jar")
    aapt2 = os.path.join(bt, "aapt2.exe")
    d8 = os.path.join(bt, "d8.bat")
    zipalign = os.path.join(bt, "zipalign.exe")
    apksigner = os.path.join(bt, "apksigner.bat")
    print("build-tools:", bt)
    print("platform   :", android_jar)

    shutil.rmtree(BUILD, ignore_errors=True)
    res = os.path.join(BUILD, "res")
    classes = os.path.join(BUILD, "classes")
    dex = os.path.join(BUILD, "dex")
    for d in (res, classes, dex):
        os.makedirs(d)
    # 原始檔也複製過去 (路徑可能有中文)
    manifest = os.path.join(BUILD, "AndroidManifest.xml")
    shutil.copy(os.path.join(HERE, "AndroidManifest.xml"), manifest)
    assets = os.path.join(BUILD, "assets")
    shutil.copytree(os.path.join(HERE, "assets"), assets)
    src = os.path.join(BUILD, "src")
    shutil.copytree(os.path.join(HERE, "src"), src)
    keystore = os.path.join(BUILD, "release.keystore")

    shutil.copytree(os.path.join(HERE, "res"), res, dirs_exist_ok=True)
    make_icons(res)
    compiled = os.path.join(BUILD, "res.zip")
    run(aapt2, "compile", "--dir", res, "-o", compiled)
    base = os.path.join(BUILD, "base.apk")
    run(aapt2, "link", "-o", base, "-I", android_jar, "--manifest", manifest,
        "-A", assets, "--min-sdk-version", MIN_SDK, "--target-sdk-version", TARGET_SDK,
        "--version-code", args.version_code, "--version-name", args.version_name, compiled)

    sources = glob.glob(os.path.join(src, "**", "*.java"), recursive=True)
    # java.* 用 JDK 的 (lambda 需要)，android.* 從 android.jar 來；d8 會再轉成 Android 可執行的格式
    run("javac", "-encoding", "UTF-8", "--release", "11", "-Xlint:-options", "-classpath", android_jar,
        "-d", classes, *sources)
    class_files = glob.glob(os.path.join(classes, "**", "*.class"), recursive=True)
    run(d8, "--release", "--min-api", MIN_SDK, "--lib", android_jar, "--output", dex, *class_files)

    unsigned = os.path.join(BUILD, "unsigned.apk")
    shutil.copy(base, unsigned)
    with zipfile.ZipFile(unsigned, "a", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(dex, "classes.dex"), "classes.dex")
    aligned = os.path.join(BUILD, "aligned.apk")
    run(zipalign, "-f", "-p", "4", unsigned, aligned)

    if os.path.exists(ks_path):
        shutil.copy(ks_path, keystore)
    else:
        run("keytool", "-genkeypair", "-keystore", keystore, "-storepass:env", "PD_KS_PASS_RUN",
            "-keypass:env", "PD_KS_PASS_RUN", "-alias", "app", "-keyalg", "RSA", "-keysize", "2048",
            "-validity", "36500", "-dname", "CN=PocketDesk")
        os.makedirs(os.path.dirname(ks_path), exist_ok=True)
        shutil.copy(keystore, ks_path)
        print(f"已產生新的簽章金鑰：{ks_path} (請備份，遺失就無法發布可覆蓋安裝的更新)")
    signed = os.path.join(BUILD, "app.apk")
    run(apksigner, "sign", "--ks", keystore, "--ks-pass", "env:PD_KS_PASS_RUN", "--ks-key-alias", "app",
        "--out", signed, aligned)
    run(apksigner, "verify", signed)
    try:
        os.remove(keystore)   # 編譯暫存資料夾不留金鑰副本
    except OSError:
        pass
    os.makedirs(DIST, exist_ok=True)
    shutil.copy(signed, out_apk)
    print(f"\n完成: {out_apk}  ({os.path.getsize(out_apk) // 1024} KB)")


if __name__ == "__main__":
    main()
