"""Render the project's SVG at native icon resolutions (Playwright Chromium)."""
from pathlib import Path
from struct import pack
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
svg = (root / "docs" / "app-icon.svg").read_text(encoding="utf-8")
png = {}
with sync_playwright() as pw:
    engine = pw.chromium.launch()
    page = engine.new_page()
    page.set_content("<style>body{margin:0}svg{width:100vw;height:100vh}</style>" + svg)
    for size in (16, 32, 48, 64, 128, 256, 512, 1024):
        page.set_viewport_size({"width": size, "height": size})
        png[size] = page.screenshot(omit_background=True)
    engine.close()

(root / "peek.png").write_bytes(png[256])
icons = [(n, p) for n, p in png.items() if n <= 256]
ico = pack("<HHH", 0, 1, len(icons))
offset = len(ico) + 16 * len(icons)
for size, data in icons:
    ico += pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
    offset += len(data)
(root / "peek.ico").write_bytes(ico + b"".join(data for size, data in icons))

icns = b""
for tag, size in zip(("icp4", "icp5", "icp6", "ic07", "ic08", "ic09", "ic10"), (16, 32, 64, 128, 256, 512, 1024)):
    icns += pack(">4sI", tag.encode(), 8 + len(png[size])) + png[size]
(root / "peek.icns").write_bytes(pack(">4sI", b"icns", len(icns) + 8) + icns)
