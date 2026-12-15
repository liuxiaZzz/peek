"""Exercise a bundled core offline with python tests/desktop_core.py /path/to/peek-core."""
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from queue import Queue
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from desktop_smoke import temporary_home


def ready_url(hub):
    ready = Queue()

    def read():
        for line in hub.stdout:
            if line.startswith("PEEK_HUB_READY "):
                ready.put(line.split()[1])
                return
        ready.put(None)

    threading.Thread(target=read, daemon=True).start()
    url = ready.get(timeout=30)
    assert url, "Core exited before announcing its hub URL"
    return url


def open_workspace(page, slides):
    page.locator("#openLocalBtn").click()
    page.locator("#wizDirList .dir-item").filter(has_text=slides.name).click()
    expect(page.locator("#wizCrumbs")).to_contain_text(slides.name)
    page.locator("#useFolderBtn").click()
    with page.expect_response("**/api/hub/open") as opened:
        page.locator("#launchWsBtn").click()
    state = opened.value.json()
    assert state.get("ok"), state
    assert Path(state["ann"]).resolve() == (slides.parent / "annotations").resolve()
    return state["url"]


def exercise(page, home):
    viewer = page.frame_locator("#viewerFrame").locator
    # Mock only the final native callback. The hub and viewer still exchange
    # their real cross-frame save-before-closing messages.
    page.evaluate("""() => {
        window.webkit = {messageHandlers: {peekClose: {postMessage(ok) { window.closeReply = ok; }}}};
        window.chrome ??= {};
        window.chrome.webview = {postMessage(ok) { window.windowsReply = ok; }};
    }""")
    urls = []
    for name in ("样本 A", "样本 B"):
        slides = home / name
        slides.mkdir()
        Image.new("RGB", (960, 640), "steelblue").save(slides / (name + ".png"))
        reference = slides / (name + ".geojson")
        original = json.dumps({"type": "Feature", "properties": {"classification": "Sample"},
                               "geometry": {"type": "Point", "coordinates": [480, 320]}}).encode()
        reference.write_bytes(original)
        urls.append(open_workspace(page, slides))
        card = viewer("#grid .card")
        expect(card).to_contain_text(name)
        with page.expect_response("**/api/tile?*") as tile, page.expect_response("**/api/ov/tile?*") as layer:
            card.click()
        assert tile.value.ok and layer.value.ok
        expect(viewer("#ovclasses")).to_contain_text("Sample")

        viewer("#drawbtn").click()
        viewer('#dbar [data-tool="poly"]').click()
        canvas = viewer("#osd")
        box = canvas.bounding_box()
        for x, y in [(0.4, 0.4), (0.6, 0.4), (0.5, 0.6)]:
            canvas.click(position={"x": box["width"] * x, "y": box["height"] * y})
        with page.expect_response("**/api/an/save") as saved:
            page.keyboard.press("Enter")
            if len(urls) == 1:
                viewer("#wsbtn").click()
                expect(page.locator("#recentList")).to_be_visible()
            else:
                page.evaluate("window.peekPrepareClose()")
                page.wait_for_function("window.closeReply !== undefined && window.windowsReply !== undefined")
                assert page.evaluate("[window.closeReply, window.windowsReply]") == [True, True]
        assert saved.value.json().get("ok")
        output = home / "annotations" / reference.name
        assert len(json.loads(output.read_bytes())["features"]) == 1
        assert reference.read_bytes() == original
    return urls


def main(core):
    engine = os.getenv("PEEK_TEST_BROWSER", "chromium")
    errors = []

    def local_only(route):
        target = urlsplit(route.request.url)
        if target.hostname == "127.0.0.1":
            return route.continue_()
        errors.append(f"Blocked external request to {target.hostname}")
        route.abort()

    with sync_playwright() as playwright, temporary_home() as home:
        env = dict(os.environ)
        for key in ("PEEK_PYTHON", "PEEK_TEST_JS", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        with playwright[engine].launch(env=env) as browser:
            page = browser.new_page(service_workers="block", viewport={"width": 1280, "height": 800})
            page.route("**/*", local_only)
            page.on("pageerror", lambda error: errors.append(str(error)))
            with subprocess.Popen([core, "--hub", "--port", "0"], env=env, cwd=home,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as hub:
                try:
                    url = ready_url(hub)
                    page.goto(url)
                    viewers = exercise(page, home)
                    assert not errors, errors
                finally:
                    hub.stdin.close()
                    try:
                        hub.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        hub.kill()
                        raise
                assert hub.returncode == 0
            for endpoint in [url, *viewers]:
                port = urlsplit(endpoint).port
                with socket.socket() as sock:
                    sock.settimeout(1)
                    assert sock.connect_ex(("127.0.0.1", port)) != 0, f"Port {port} still open"
    print(f"Offline desktop core test passed on {sys.platform} ({engine})")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
