"""Exercise a bundled core offline with python tests/desktop_core.py /path/to/peek-core."""
from http.client import HTTPConnection, HTTPSConnection
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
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


def assert_stopped(endpoint):
    port = urlsplit(endpoint).port
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return
        time.sleep(0.1)
    raise AssertionError(f"Port {port} still open")


def check_packaged_share(core, env, home):
    """Create the first certificate with the installed runtime, then verify a loopback share."""
    slides = home / "share-check"
    slides.mkdir()
    Image.new("RGB", (64, 64)).save(slides / "test.png")

    def control(action, options):
        proc = subprocess.run([core, "--share-ctl", action, "--share-json", json.dumps(options)],
                              cwd=home, env=env, stdout=subprocess.PIPE, check=True, timeout=40)
        result = json.loads(proc.stdout)
        assert result.get("ok"), result.get("error")
        return result

    share = control("start", {"path": str(slides), "bind": "127.0.0.1"})["share"]
    try:
        cert = Path(env["PEEK_CONFIG_DIR"]) / "tls" / "cert.pem"
        context = ssl.create_default_context(cafile=str(cert))
        for path, status in (("/", 403), (urlsplit(share["url"]).path, 303)):
            conn = HTTPSConnection("127.0.0.1", share["port"], context=context, timeout=10)
            try:
                conn.request("GET", path)
                assert conn.getresponse().status == status
            finally:
                conn.close()
    finally:
        control("stop", {"id": share["id"]})
    assert_stopped(share["url"])


def check_hub_crash(core, env, home):
    """Kill the hub without running shutdown_all. Its viewer must still exit."""
    slides = home / "crash-check"
    slides.mkdir()
    Image.new("RGB", (64, 64)).save(slides / "test.png")
    with subprocess.Popen([core, "--hub", "--port", "0"], env=env, cwd=home,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as hub:
        try:
            url = urlsplit(ready_url(hub))
            conn = HTTPConnection("127.0.0.1", url.port, timeout=30)
            try:
                conn.request("POST", "/api/hub/open?" + url.query, json.dumps({"target": str(slides)}))
                viewer = json.load(conn.getresponse())
            finally:
                conn.close()
            assert viewer.get("ok"), viewer
            with socket.create_connection(("127.0.0.1", urlsplit(viewer["url"]).port), timeout=2):
                pass
        finally:
            hub.kill()
            hub.wait(timeout=10)
    assert_stopped(viewer["url"])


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


def check_login(page):
    # Intercept only the SSH endpoint. No keys or network access are needed.
    login = "**/api/hub/connect"
    attempts = []

    def respond(route):
        attempts.append(route.request.post_data_json)
        code = "ALIAS_CONFLICT" if len(attempts) == 1 else "KEY_ONLY"
        route.fulfill(json={"ok": False, "code": code, "need_password": False})

    page.route(login, respond)
    page.locator(".add-card").click()
    expect(page.locator("#inHost")).to_be_focused()
    page.locator("#inHost").fill("alice@example.invalid")
    page.locator("#inPort").fill("2222")
    page.locator("#inAlias").fill("lab")
    page.locator("#btnConnectSrv").click()
    expect(page.locator("#addSrvErr")).to_be_visible()
    expect(page.locator("#inAlias")).to_be_focused()
    expect(page.locator("#inHost")).to_have_value("alice@example.invalid")
    expect(page.locator("#inPort")).to_have_value("2222")
    page.locator("#inAlias").fill("other")
    page.locator("#btnConnectSrv").click()
    expect(page.locator("#busyErr")).to_contain_text("SSH")
    expect(page.locator("#pwdModal")).to_be_hidden()
    submitted = [(r["host"], r["port"], r["alias"]) for r in attempts]
    assert submitted == [("alice@example.invalid", "2222", alias) for alias in ("lab", "other")], submitted
    page.locator("#busyCloseBtn").click()
    page.unroute(login, respond)


def exercise(page, home):
    check_login(page)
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


def check_comparison(browser, url, home, errors):
    """Simulate only the shell that receives commands and presents a second web view."""
    context = browser.new_context(viewport={"width": 690, "height": 760})
    context.add_init_script("""if (window === top) {
        window.chrome ??= {};
        window.commands = [];
        window.chrome.webview = {postMessage(cmd) { window.commands.push(cmd); }};
    }""")

    def window(wid, extra=""):
        p = context.new_page()
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.goto(url + "&w=" + wid + "&pick=1" + extra)
        return p, p.frame_locator("#viewerFrame").locator

    def new_window(p, find):
        button = find("#newWindowBtn")
        expect(button).to_be_visible()
        assert find("header").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        button.click()
        p.wait_for_function("commands.length > 0", timeout=8000)
        assert p.evaluate("commands.splice(0)") == ["new"]

    def compare(p, control, modifiers=None):
        control.click(modifiers=modifiers or [])
        p.wait_for_function("commands.some(c => c.startsWith('compare:'))", timeout=8000)
        ticket = p.evaluate("commands.pop().slice(8)")
        assert len(ticket) == 32
        return "&compare=" + ticket

    slides = home / "Pair" / "Slides"
    slides.mkdir(parents=True)
    names = ["A #1.png", "B & 2.png"]
    for name, color in zip(names, ("orange", "steelblue")):
        Image.new("RGB", (1280, 960), color).save(slides / name)
    first_id, second_id, third_id = ("a"*32, "b"*32, "c"*32)

    # New Window must work before either window has a workspace or a slide.
    home_id = "e"*32
    start, _ = window(home_id)
    expect(start.locator("#newWindowBtn")).to_contain_text(
        re.compile("新建窗口|new window", re.I), use_inner_text=True)
    new_window(start, start.locator)
    left, a = window(first_id)
    for p in (start, left):
        expect(p.locator("#openLocalBtn")).to_be_visible()
        expect(p.locator("#viewerFrame")).to_be_hidden()
    start.locator("#openLocalBtn").click()
    draft = start.locator("#directPathIn")
    draft.fill(str(slides))
    new_window(start, start.locator)
    expect(draft).to_be_visible()
    expect(draft).to_have_value(str(slides))

    viewer_url = open_workspace(left, slides, direct=True)
    expect(a("#grid .card.file")).to_have_count(2)
    a("#filter").fill(names[0])
    expect(a("#grid .card.file")).to_have_count(1)
    new_window(left, a)
    expect(a("#filter")).to_have_value(names[0])
    expect(a("#grid .card.file")).to_have_count(1)
    a("#filter").clear()
    expect(a("#grid .card.file")).to_have_count(2)
    a("#grid .card.file").first.click()
    expect(a("#title")).to_have_text(names[0])
    expect(a("#viewerState")).to_be_hidden()
    image = a("#osd").evaluate_handle("() => osd.world.getItemAt(0)")
    new_window(left, a)
    expect(a("#title")).to_have_text(names[0])
    assert image.evaluate("item => !!item && item === osd.world.getItemAt(0)")
    expect(draft).to_have_value(str(slides))

    right, b = window(second_id, compare(left, a("#compareBtn")))
    expect(b("#grid .card.file")).to_have_count(2)
    b("#grid .card.file").last.click()
    expect(b("#title")).to_have_text(names[1])
    expect(a("#title")).to_have_text(names[0])
    expect(a("#osd canvas").first).to_be_visible()
    expect(b("#osd canvas").first).to_be_visible()
    for panel in (a, b):
        assert panel("header").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    right.keyboard.press("Escape")
    shortcut = "Meta" if sys.platform == "darwin" else "Control"
    third, c = window(third_id, compare(right, b("#grid .card.file").last, [shortcut]))
    expect(c("#title")).to_have_text(names[1])
    expect(b("#grid")).to_be_visible()
    copy_id = "d"*32
    duplicate, d = window(copy_id, compare(third, c("#compareBtn"), ["Shift"]))
    expect(d("#title")).to_have_text(names[1])
    expect(d("#osd canvas").first).to_be_visible()
    expect(c("#viewerState")).to_be_hidden()
    expect(d("#viewerState")).to_be_hidden()
    expect(duplicate.locator("#viewerFrame")).to_be_focused()
    duplicate.keyboard.press("ArrowLeft")
    expect(d("#title")).to_have_text(names[0])
    expect(c("#title")).to_have_text(names[1])
    for page, wid in ((start, home_id), (duplicate, copy_id), (left, first_id),
                      (right, second_id), (third, third_id)):
        expect(c("#osd canvas").first).to_be_visible()
        page.evaluate("window.peekPrepareClose()")
        page.wait_for_function("commands.includes(true)", timeout=8000)
        page.close()
        assert context.request.post(url.replace("/?t=", "/api/hub/bye?t=") + "&w=" + wid).ok
    assert_stopped(viewer_url)
    context.close()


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
                    check_comparison(browser, url, home, errors)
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
                assert_stopped(endpoint)
        check_packaged_share(core, env, home)
        check_hub_crash(core, env, home)
    print(f"Offline desktop core test passed on {sys.platform} ({engine})")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
