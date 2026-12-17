"""Run with python tests/desktop_smoke.py after installing Pillow, numpy and
Playwright (including Chromium). Set PEEK_TEST_BROWSER=webkit to use WebKit
or PEEK_TEST_CLI to the installed peek launcher to test the full installation.
For offline runs, point PEEK_TEST_JS to a
directory containing openseadragon.min.js and polygon-clipping.umd.min.js.
"""
import json
import os
import re
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peek_server


def exercise_selection(page):
    """Click off-centre targets on both axes through the actual OpenSeadragon mouse tracker."""
    page.locator('#dbar [data-tool=""]').click()
    # Original, horizontal, vertical, both, 90° rotation, rotated + horizontal.
    for keys, flip, degrees in [("", False, 0), ("x", True, 0), ("xy", True, 180),
                                ("x", False, 180), ("xyr", False, 90), ("x", True, 90)]:
        for key in keys:
            page.keyboard.press(key)
        page.wait_for_function("""([flip, degrees]) => OV.key && !osd.isAnimating() &&
            osd.viewport.getFlip() === flip &&
            (osd.viewport.getRotation(true) % 360 + 360) % 360 === degrees""", arg=[flip, degrees])
        # The server resolves reference detections. A local working polygon must supersede that hit.
        x, y = page.evaluate("imgToScreen().xy(270, 210)")
        page.locator("#osd").click(position={"x": x, "y": y})
        expect(page.locator("#sel path")).to_be_visible()
        assert page.evaluate("OV.selected.det")
        box = page.locator("#edit path").first.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        expect(page.locator("#sel path")).to_have_count(0)
        expect(page.locator('#edit path[stroke="#ffe14d"]')).to_be_visible()
    page.evaluate("xfReset()")


def exercise(page, url, overlay):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    if js := os.getenv("PEEK_TEST_JS"):
        page.route("https://cdn.jsdelivr.net/**/*.js",
                   lambda route: route.fulfill(path=Path(js) / Path(route.request.url).name))
    find, press = page.locator, page.keyboard.press
    cards = find("#grid .card")
    # A direct image launch must still allow navigation back to the root.
    with page.expect_response("**/api/tile?*") as tile:
        page.goto(url)
    assert tile.value.ok, tile.value.status
    expect(find("#osd canvas").first).to_be_visible()
    expect(find("#title")).to_have_text("beta #2.png")
    find("#zoom").click()
    expect(find("#zoom")).to_have_text("100%")
    press("Escape")
    expect(cards).to_have_count(3)
    find('[data-tip="hideSide"]').click()
    expect(find("#sidebar")).to_be_hidden()
    find("#showSide").click()
    find('[data-scope="ov"]').click()
    expect(cards.locator(".name")).to_have_text(["alpha.png"])
    cards.click()
    expect(find('[data-tip="next"]')).to_be_disabled()
    press("Escape")
    find('[data-scope="all"]').click()
    press("/")
    expect(find("#filter")).to_be_focused()
    find("#filter").fill("BETA")
    expect(cards).to_have_count(1)
    expect(cards).to_contain_text("beta #2.png")
    press("Escape")
    find("#order").select_option("desc")
    find("#listView").click()
    find("#theme").click()
    page.reload()
    expect(find("html")).to_have_css("color-scheme", "dark")
    expect(find("#grid.list .name")).to_have_text(["gamma.png", "beta #2.png", "alpha.png"])
    find("#theme").click()
    expect(find("html")).to_have_css("color-scheme", "light")
    find("#gridView").click()
    expect(find("#gridView")).to_have_attribute("aria-pressed", "true")

    cards.last.click()
    expect(find("#index")).to_have_text("3 / 3")
    press("?")
    expect(find("#help")).to_be_visible()
    press("r")
    press("e")
    press("Escape")
    expect(find("#help")).to_be_hidden()
    expect(find("#dbar")).to_be_hidden()
    expect(find("#xf-r")).to_have_value("0")
    press("ArrowRight")
    expect(find("#dims")).to_contain_text("840")
    press("ArrowLeft")
    expect(find("#dims")).to_contain_text("960")
    press("r")
    find("#adjbtn").click()
    expect(find("#xf-r")).to_have_value("90")
    find("#xfreset").click()
    expect(find("#xf-r")).to_have_value("0")
    find("#adj-b").press("ArrowRight")
    expect(find("#adjv-b")).to_have_text("+1")
    find("#adjbtn").click()
    expect(find("#adjp")).to_be_hidden()

    if not find("#ovp").is_visible():
        press("o")
    expect(find("#ovclasses")).to_contain_text("Sample")
    press("h")
    expect(find("#ovShow")).not_to_be_checked()
    press("h")
    expect(find("#ovShow")).to_be_checked()
    find('[data-tab="an"]').click()
    expect(find("#anlist .anr")).to_have_count(1)
    press("o")

    find("#drawbtn").click()
    find('#dbar [data-tool="poly"]').click()
    canvas = find("#osd")
    box = canvas.bounding_box()
    for x, y in [(0.58, 0.54), (0.7, 0.54), (0.64, 0.69)]:
        canvas.click(position={"x": box["width"] * x, "y": box["height"] * y})
    press("Enter")
    expect(find("#dsave")).to_be_enabled()
    find('#dbar [data-act="undo"]').click()
    expect(find("#dsave")).to_be_disabled()
    find('#dbar [data-act="redo"]').click()
    expect(find("#dsave")).to_be_enabled()
    exercise_selection(page)
    with page.expect_response("**/api/ov/save") as save:
        find("#dsave").click()
    assert save.value.ok, save.value.status
    expect(find("#andirty")).to_be_empty()
    expect(find("#anlist .anr")).to_have_count(2)
    assert len(json.loads(overlay.read_text())["features"]) == 3
    find('#dbar [data-act="close"]').click()
    press("Escape")
    expect(find("#grid")).to_be_visible()
    expect(find("#viewer")).to_be_hidden()
    assert not errors, errors


@contextmanager
def server_url(app, image):
    cli = os.getenv("PEEK_TEST_CLI")
    if cli:
        process = subprocess.Popen([cli, "--no-open", "--python", sys.executable, str(image)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            for line in process.stdout:
                match = re.search(rb"http://localhost:(\d+)/", line)
                if match:
                    yield "http://127.0.0.1:" + match[1].decode() + "/"
                    return
            raise RuntimeError("The installed launcher exited before printing the viewer URL")
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    # The .cmd, PowerShell and Python are all children of this test.
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True)
                else:
                    process.terminate()
            process.wait(timeout=10)
        return
    with ThreadingHTTPServer(("127.0.0.1", 0), peek_server.make_handler(app)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()


def main():
    if peek_server.numpy is None:
        raise SystemExit("Install numpy to test GeoJSON overlays.")
    with TemporaryDirectory() as tmp, sync_playwright() as playwright:
        root = Path(tmp) / "图片 samples"
        root.mkdir()
        Image.new("RGB", (960, 640), "steelblue").save(root / "alpha.png")
        Image.new("RGB", (720, 480), "coral").save(root / "beta #2.png")
        Image.new("RGB", (840, 560), "teal").save(root / "gamma.png")
        overlay = root / "alpha.geojson"
        overlay.write_text(json.dumps({"type": "FeatureCollection", "features": [{
            "type": "Feature", "properties": {"objectType": "annotation", "classification": "Sample"},
            "geometry": {"type": "Polygon", "coordinates": [[[10, 10], [100, 10], [50, 80], [10, 10]]]},
        }, {
            "type": "Feature", "properties": {"objectType": "detection", "classification": "Cell"},
            "geometry": {"type": "Polygon", "coordinates": [[[225, 180], [315, 180], [270, 255], [225, 180]]]},
        }]}))
        # A matching subfolder must agree with the overlay loader, even when
        # the root path includes an alias (for example /var on macOS).
        nested = root / "gamma" / "cell_detection"
        nested.mkdir(parents=True)
        example = nested / "cells.geojson"
        example.write_text('{"type":"FeatureCollection","features":[]}')
        app = peek_server.App(root / "beta #2.png")
        assert app.listing("gamma/cell_detection")["path"] == "gamma/cell_detection"
        assert next(e for e in app.listing("")["entries"] if e["name"] == "gamma.png")["ov"]
        example.unlink()
        nested.rmdir()
        nested.parent.rmdir()
        engine = os.getenv("PEEK_TEST_BROWSER", "chromium")
        with server_url(app, root / "beta #2.png") as url:
            with playwright[engine].launch() as browser:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                exercise(page, url, overlay)
    print(f"Desktop smoke test passed on {sys.platform} ({engine})")


if __name__ == "__main__":
    main()
