@echo off
chcp 65001 >nul
rem PocketDesk 隨身桌面 — 開發用啟動：安裝依賴後以 python -m pocketdesk 執行
rem 參數會原樣轉給程式，例如：啟動.bat --lan-only  或  啟動.bat --console
cd /d "%~dp0"
where python >nul 2>nul || (
  echo 找不到 Python，請先安裝 Python 3.11 以上版本並勾選「Add python.exe to PATH」。
  pause
  exit /b 1
)
python -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo 安裝依賴失敗，請檢查網路連線後再試一次。
  pause
  exit /b 1
)
python -m pocketdesk %*
if errorlevel 1 (
  echo.
  echo PocketDesk 異常結束，日誌在 %%APPDATA%%\PocketDesk\logs
  pause
)
