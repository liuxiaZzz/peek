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


def check_sidebar(page, panel, handle, dx, saved=None):
    """Drag the divider now, then verify and reset it after a new page loads."""
    expect(handle).to_be_visible()
    if saved:
        original, resized = saved
        expect(panel).to_have_css("width", resized)
        handle.dblclick()
        expect(panel).to_have_css("width", original)
        return

    width = "el => getComputedStyle(el).width"
    original = panel.evaluate(width)
    handle.hover()
    box = handle.bounding_box()
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + dx, box["y"] + box["height"] / 2, steps=6)
    page.mouse.up()
    expect(panel).not_to_have_css("width", original)
    resized = panel.evaluate(width)
    assert float(resized[:-2]) > float(original[:-2]) + 24, (original, resized)
    return original, resized


def open_workspace(page, slides, direct):
    page.locator("#openLocalBtn").click()
    crumbs = page.locator("#wizCrumbs .crumb").last
    if direct:
        path = page.locator("#directPathIn")
        path.fill(str(slides.parent))
        path.press("Enter")
        expect(crumbs).to_have_text(slides.parent.name)
        path.fill(str(slides.parent / "missing"))
        page.locator("#goPathBtn").click()
        expect(page.locator("#pathError")).to_be_visible()
        expect(crumbs).to_have_text(slides.parent.name)
        # Selecting a freshly typed path must not silently use the previous folder.
        path.fill(str(slides))
    else:
        page.locator("#wizDirList .dir-item").filter(has_text=slides.name).click()
        expect(crumbs).to_have_text(slides.name)
    page.locator("#useFolderBtn").click()
    expect(page.locator("#s2SlidesVal")).to_contain_text(slides.name)
    with page.expect_response("**/api/hub/open") as opened:
        page.locator("#launchWsBtn").click()
    state = opened.value.json()
    assert state.get("ok"), state
    assert Path(state["ann"]).resolve() == (slides.parent / "annotations").resolve()
    return state["url"]


def exercise(page, home):
    workspace = (page.locator("#sidebar"), page.locator("#workspaceResize"), 56)
    size = check_sidebar(page, *workspace)
    page.reload()
    check_sidebar(page, *workspace, size)
    viewer = page.frame_locator("#viewerFrame").locator
    # Mock only the final native callback. The hub and viewer still exchange
    # their real cross-frame save-before-closing messages.
    page.evaluate("""() => {
        window.webkit = {messageHandlers: {peekClose: {postMessage(ok) { window.closeReply = ok; }}}};
        window.chrome ??= {};
        window.chrome.webview = {postMessage(ok) { window.windowsReply = ok; }};
    }""")
    urls = []
    gallery = inspector = None
    for slides in (home / "media" / "Archive" / "Confocal scans" / "slides" / "样本 A", home / "样本 B"):
        name = slides.name
        slides.mkdir(parents=True)
        Image.new("RGB", (960, 640), "steelblue").save(slides / (name + ".png"))
        reference = slides / (name + ".geojson")
        original = json.dumps({"type": "Feature", "properties": {"classification": "Sample"},
                               "geometry": {"type": "Point", "coordinates": [480, 320]}}).encode()
        reference.write_bytes(original)
        urls.append(open_workspace(page, slides, direct=not urls))
        card = viewer("#grid .card")
        expect(card).to_contain_text(name)
        gallery = check_sidebar(page, viewer("#sidebar"), viewer("#galleryResize"), 64, gallery)
        if len(urls) == 1:
            search = viewer("#filter")
            search.fill(str(slides.parent))
            search.press("Enter")
            expect(page.locator("#wizCrumbs .crumb").last).to_have_text(slides.parent.name)
            page.locator("#wizBackBtn").click()
            page.locator("#resumeViewerBtn").click()
            search.clear()
            expect(card).to_contain_text(name)
        with page.expect_response("**/api/tile?*") as tile, page.expect_response("**/api/ov/tile?*") as layer:
            card.click()
        assert tile.value.ok and layer.value.ok
        expect(viewer("#ovclasses")).to_contain_text("Sample")
        viewer("#layerbtn").click()
        viewer('[data-tab="ov"]').click()
        expect(viewer('[data-t="drophint"], [data-t="clshint"]')).to_have_count(0)
        inspector = check_sidebar(page, viewer("#ovp"), viewer("#inspectorResize"), -72, inspector)
        viewer("#layerbtn").click()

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
        output = slides.parent / "annotations" / reference.name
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
