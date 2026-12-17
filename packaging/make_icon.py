"""產生 App 圖示：packaging/pocketdesk.ico (多尺寸) 與 pocketdesk/web/icon.svg。

圖形與托盤圖示共用 pocketdesk/tray.py 的 draw_icon (藍底圓角方形 + 螢幕 + 手機)。
用法：python packaging/make_icon.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICO = ROOT / "packaging" / "pocketdesk.ico"
SVG = ROOT / "pocketdesk" / "web" / "icon.svg"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)

# 與 draw_icon 相同的幾何 (512 座標)
SVG_TEXT = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">
  <title>PocketDesk</title>
  <rect width="512" height="512" rx="110" fill="#2F7CF6"/>
  <rect x="95" y="130" width="295" height="200" rx="8" fill="none" stroke="#fff" stroke-width="22"/>
  <rect x="205" y="345" width="75" height="40" fill="#fff"/>
  <rect x="165" y="380" width="155" height="20" fill="#fff"/>
  <rect x="330" y="215" width="100" height="195" rx="18" fill="#2F7CF6"/>
  <rect x="345" y="230" width="70" height="165" rx="9" fill="none" stroke="#fff" stroke-width="14"/>
  <circle cx="380" cy="375" r="8" fill="#fff"/>
</svg>
"""


def _draw_icon():
    """單獨載入 tray.py (不匯入整個套件，避免拉進 aiortc 等重量級模組)。"""
    path = ROOT / "pocketdesk" / "tray.py"
    spec = importlib.util.spec_from_file_location("_pocketdesk_tray_icon", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.draw_icon


def main() -> int:
    draw_icon = _draw_icon()
    images = [draw_icon(s) for s in SIZES]
    big = images[-1]
    ICO.parent.mkdir(parents=True, exist_ok=True)
    # 每個尺寸各自繪製 (小尺寸線條加粗)，不讓 PIL 從 256 直接縮
    big.save(ICO, format="ICO", sizes=[(s, s) for s in SIZES], append_images=images[:-1])
    SVG.parent.mkdir(parents=True, exist_ok=True)
    SVG.write_text(SVG_TEXT, encoding="utf-8", newline="\n")
    print(f"已產生 {ICO.relative_to(ROOT)} ({', '.join(map(str, SIZES))})")
    print(f"已產生 {SVG.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
