# PocketDesk 隨身桌面 — 建置說明

本文說明如何從原始碼執行、測試，以及打包 Windows exe 與 Android APK。

---

## 1. 環境需求

| 項目 | 版本 | 用途 |
|---|---|---|
| Windows | 10 / 11 64 位元 | 主機端只支援 Windows |
| Python | 3.11 以上（開發使用 3.14） | 主機端、測試、打包腳本 |
| JDK | 21（`javac`、`keytool`、`jar` 要在 PATH） | 編譯 Android App |
| Android SDK | build-tools **36.0.0**、platforms **android-36** | 編譯 Android App（不需要 Android Studio / Gradle） |
| Inno Setup 6（選用） | `ISCC.exe` | 產生 `setup.exe` 安裝程式 |
| Node.js（選用） | 任意 | `node --check` 檢查網頁中的 JavaScript |

Android SDK 的位置依序找：環境變數 `ANDROID_HOME`、`ANDROID_SDK_ROOT`、`%LOCALAPPDATA%\Android\Sdk`。
可以只安裝 Android 的 command-line tools，再用 `sdkmanager "build-tools;36.0.0" "platforms;android-36"` 安裝所需元件。

---

## 2. 從原始碼執行

```bat
cd screen_share
python -m pip install -r requirements-dev.txt
python -m pocketdesk --console
```

- `--console`：不建系統匣與置頂提示，日誌輸出到終端機。
- 開發時建議設定 `POCKETDESK_HOME` 指向暫存資料夾，避免動到 `%APPDATA%\PocketDesk` 的正式設定與配對碼：

  ```bat
  set POCKETDESK_HOME=%TEMP%\pocketdesk-dev
  python -m pocketdesk --console --offline
  ```

- `--offline`：不發布位置資訊到 ntfy.sh、不開 Cloudflare 通道。開發測試時請優先使用。

也可以 `pip install -e .`，之後直接執行 `pocketdesk` 指令（進入點 `pocketdesk.app:main`）。

---

## 3. 測試

```bat
python -m pytest -q
```

- 測試不需要螢幕、網路，也不會真的移動滑鼠或按鍵（`Controller` / `user32` 都以假物件取代）。
- 設定在 `pyproject.toml` 的 `[tool.pytest.ini_options]`：`asyncio_mode = "auto"`、`testpaths = ["tests"]`。
- 若 PATH 中有 `javac`，會額外編譯一個小程式驗證 Java 端的配對推導 / 解密與 Python 一致；沒有則略過。
- 網頁 JavaScript 語法檢查（選用）：把 `<script>` 內容抽出後用 `node --check` 檢查。

撰寫測試時請遵守：

- 不要綁定 8000 / 8001 / 8443 等正式埠，用 18000 以上或系統分配的埠（`port=0`），並以 `POCKETDESK_HOME` 指向暫存資料夾。
- 不要啟動 cloudflared、不要 POST 到 ntfy.sh（使用 `offline=True` / `Publisher(enabled=False)`）。

---

## 4. 打包 Windows exe

```bat
python packaging\build_exe.py
```

流程：

1. `packaging/make_icon.py` 產生 `pocketdesk.ico`。
2. PyInstaller 以 `packaging/pocketdesk.spec` 打包：onedir、windowed（無主控台視窗）、名稱 `PocketDesk`，
   內含 `pocketdesk/web/*`。
3. 若這台電腦找得到 cloudflared（PATH、Program Files、`%LOCALAPPDATA%\PocketDesk\bin`），複製到
   `dist\PocketDesk\bin\`，使用者第一次開外網時就不需要再下載。
4. 壓縮成 **`dist\PocketDesk-2.0.0-win64.zip`**。
5. 若找得到 Inno Setup 的 `ISCC.exe`，再以 `packaging/installer.iss` 編出 **`dist\PocketDesk-2.0.0-setup.exe`**。

驗證：

```bat
dist\PocketDesk\PocketDesk.exe --version
```

要能執行並印出 `2.0.0`。

注意事項：

- exe 沒有程式碼簽章，使用者第一次執行會看到 SmartScreen 警告（見 [疑難排解](TROUBLESHOOTING.md#smartscreen-警告)）。
  若有程式碼簽章憑證，可在打包後以 `signtool sign /fd SHA256 /tr <時間戳伺服器> /td SHA256 <檔案>` 簽署
  `PocketDesk.exe` 與 `setup.exe`。
- 部分防毒軟體對 PyInstaller 產物誤判，發布前可先上傳到 VirusTotal 檢查。

---

## 5. 建置 Android APK

```bat
set PD_KS_PASS=<你的 keystore 密碼>
rem 選用：keystore 不在預設位置時
set PD_KEYSTORE=D:\secure\pocketdesk.keystore
python android\build_apk.py
```

輸出：**`dist\PocketDesk-2.0.0.apk`**（versionName 2.0.0、versionCode 3、套件名稱 `com.cxu.screenshare`，
維持與 1.x 相同以便覆蓋安裝）。

流程：`aapt2` 編譯資源 → `javac` 編譯 → `d8` 轉 dex → 打包 → `zipalign` → `apksigner` 簽章。

> **為什麼要複製到 `%TEMP%`？** Android 的 `aapt2` 等工具無法處理含非 ASCII 字元（例如中文）的路徑，
> 所以 `build_apk.py` 會先把原始碼複製到 `%TEMP%` 底下的英文資料夾再編譯，完成後把 APK 複製回 `dist\`。
> 專案放在中文路徑下是正常的，不需要搬移。

安裝到手機測試：

```bat
adb install -r dist\PocketDesk-2.0.0.apk
```

---

## 6. keystore（簽章金鑰）

Android 用簽章判斷「是不是同一個 App」。**之後所有更新都必須用同一個 keystore 簽章**，否則使用者無法覆蓋安裝，
只能解除安裝舊版（並遺失 App 內的電腦清單）。反過來說，**拿到 keystore 與密碼的人就能簽出被手機當成「更新」的 App**
（會沿用 App 內存的配對碼與已開啟的協助工具權限），所以它必須和專案分開保管。

- 位置：環境變數 `PD_KEYSTORE`；未設定時用 `%LOCALAPPDATA%\PocketDesk-signing\release.keystore`（別名 `app`）。
  **不要放在專案資料夾**：專案在共用磁碟上，能讀這個資料夾的人都拿得到。
- 密碼：環境變數 `PD_KS_PASS`，**必填**。沒設定 `build_apk.py` 會直接停止，不再使用任何預設密碼。
- **第一次建置**找不到 keystore 時，`build_apk.py` 會用 `keytool` 自動產生（PKCS12、RSA 2048、有效 100 年），
  密碼就是當時的 `PD_KS_PASS`，存到上面的位置。
- 編譯暫存資料夾裡的 keystore 副本在簽章後會刪除。
- 刻意不放在 `%LOCALAPPDATA%\PocketDesk`：解除安裝時選「刪除設定」會清掉那個資料夾。

### 從舊版（金鑰放在 `android\release.keystore`）搬移

1.x / 2.0 測試版把 keystore 放在 `android\release.keystore`，密碼寫在原始碼裡（`screenshare`），
等於公開。`build_apk.py` 發現金鑰還在舊位置會拒絕建置。請照下面做（**不要**直接刪掉讓它產生新的，
換金鑰後已安裝的 App 無法覆蓋更新）：

1. 把 `android\release.keystore` 移到 `%LOCALAPPDATA%\PocketDesk-signing\release.keystore`（或自訂位置並設 `PD_KEYSTORE`），
   確認共用磁碟上不再留有副本（包含資源回收筒與磁碟的版本記錄）。
2. 改密碼：

   ```bat
   keytool -storepasswd -keystore "%LOCALAPPDATA%\PocketDesk-signing\release.keystore"
   ```

   PKCS12 格式的金鑰密碼與 keystore 密碼相同，改這一個就夠了（`keytool -keypasswd` 在 PKCS12 上不支援）。
   若是舊的 JKS 格式，另外執行 `keytool -keypasswd -alias app -keystore <路徑>` 設成相同的值。
3. 之後以新密碼設定 `PD_KS_PASS`（使用者環境變數或 CI 秘密設定，不要寫進 `.bat` 或版本控制）。
4. 如果懷疑金鑰在共用磁碟期間已被別人複製，改密碼並不能補救（對方手上的副本仍是舊密碼）：
   改用 APK Signature Scheme v3 的金鑰輪替（`apksigner rotate` 產生 lineage，再以新金鑰 + `--lineage` 簽章），
   讓之後的更新改由新金鑰簽署。

### 備份

`*.keystore` 已列在 `.gitignore`，**不會進版本控制**。請務必**另外備份**：
複製到加密的隨身碟或密碼管理器的附件，至少兩份、放在不同地方，並記下密碼。遺失任何一個都無法再發布可覆蓋安裝的更新。

---

## 7. 發布新版本的檢查清單

版本號分散在以下位置，發版時要一起修改：

| 檔案 | 欄位 |
|---|---|
| `pocketdesk/__init__.py` | `__version__`（`/ping`、`--version`、控制台都讀這裡） |
| `pyproject.toml` | `[project] version` |
| `android/build_apk.py` | `VERSION_NAME`、`VERSION_CODE`（**每次發布都要 +1**，否則 Android 不會視為更新） |
| `packaging/installer.iss` | 安裝程式版本（若有寫死） |
| `CHANGELOG.md` | 新增一節 |

步驟：

1. `python -m pytest -q` 全綠。
2. `python packaging\build_exe.py`，執行 `dist\PocketDesk\PocketDesk.exe --version` 確認版本。
3. 執行 `python android\build_apk.py`（沒設定 `PD_KS_PASS` 時會在終端機詢問密碼），在實機上覆蓋安裝舊版測試。
4. 實際測一次：區網連線、外網通道連線、剪貼簿、傳檔案、電腦看手機。
5. 發布 `PocketDesk-x.y.z-win64.zip`、`PocketDesk-x.y.z-setup.exe`、`PocketDesk-x.y.z.apk`，附上 SHA-256：

   ```bat
   certutil -hashfile dist\PocketDesk-2.0.0.apk SHA256
   ```
