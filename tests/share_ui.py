"""Run python tests/share_ui.py to exercise sharing without opening an HTTPS listener."""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from desktop_core import ready_url
from desktop_smoke import temporary_home


def exercise(page, url, slides):
    find = page.locator
    requests, shares = [], []
    host = "lab.example.invalid"
    recent = dict(target=str(slides), ann=str(slides.parent / "other" / "annotations"), classes="Sample")

    def intercept(route):
        req = route.request
        dest = urlsplit(req.url)
        if dest.netloc != urlsplit(url).netloc:
            return route.abort()
        if dest.path == "/api/hub/share":
            data = req.post_data_json
            requests.append(data)
            if data["action"] == "start":
                key = str(len(requests))
                link = "https://example.invalid:8843/s/" + key
                remote = host if data["target"].startswith(host + ":") else ""
                share = dict(id=key, port=8843, url=link, urls=[link], host=remote, target=data["target"],
                             path=data["target"].removeprefix(host + ":"), ann=data.get("ann", ""),
                             classes=data.get("classes", ""))
                shares.append(share)
                return route.fulfill(json={"ok": True, "share": share,
                                           "shares": [s for s in shares if s["host"] == remote]})
            if data["action"] == "stop":
                shares[:] = [s for s in shares if s["id"] != data["id"]]
                return route.fulfill(json={"ok": True, "shares": shares, "stopped": [data["id"]]})
            return route.abort()
        if dest.path == "/api/hub/state":
            response = route.fetch()
            return route.fulfill(response=response, json={
                **response.json(), "shares": shares, "recent": [recent],
                "hosts": [{"alias": host, "source": "config"}],
            })
        if dest.path in ("/api/hub/connect", "/api/hub/ls") and req.post_data_json.get("host") == host:
            path = req.post_data_json.get("path") or "/home/student"
            folder = dict(pwd=path, parent="/", dirs=[], jumps=[], n_img=1, n_geo=0)
            return route.fulfill(json={"ok": True, "host": host, "dir": folder})
        if dest.path == "/api/hub/ls" and not req.post_data_json.get("host"):
            return route.continue_()
        if dest.path in ("/", "/api/hub/ping", "/api/hub/bye"):
            return route.continue_()
        return route.abort()

    page.route("**/*", intercept)
    # Simulate clipboard denial even when the browser supports the legacy fallback.
    page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
        writeText: async text => {
            if (!window.allowCopy) throw new Error("Clipboard unavailable");
            window.copied = text;
        }
    }});
    document.execCommand = () => false;""")
    page.goto(url)
    expect(find("html")).to_have_attribute("lang", "zh-CN")

    # A missing path must not silently share the previously selected folder.
    find("#openShareCardBtn").click()
    expect(find("#wizStep1")).to_be_visible()
    find("#directPathIn").fill(str(slides / "missing"))
    find("#useFolderBtn").click()
    expect(find("#pathError")).to_be_visible()
    assert not requests
    find("#directPathIn").fill(str(slides))
    find("#useFolderBtn").click()
    expect(find("#shareModal")).to_be_visible()
    expect(find("#wizStep2")).to_be_hidden()
    assert len(requests) == 1 and requests[0]["action"] == "start"
    assert Path(requests[0]["target"]).resolve() == slides and not requests[0].get("ann")
    expect(find("#shareUrlIn")).to_have_value(shares[0]["url"])
    expect(find("#sharePortIn")).to_be_hidden()
    expect(find("#rotateShareBtn")).to_be_hidden()
    find("#copyShareBtn").click()
    expect(find("#shareErr")).to_be_visible()
    expect(find("#copyShareBtn")).not_to_contain_text("已复制")
    page.evaluate("window.allowCopy = true")
    find("#copyShareBtn").click()
    page.wait_for_function("window.copied === document.querySelector('#shareUrlIn').value")
    find("#shareDetails summary").click()
    expect(find("#sharePortIn")).to_have_value("8843")
    expect(find("#rotateShareBtn")).to_be_visible()
    find("#doneShareBtn").click()
    expect(find("#sharesList")).to_contain_text(slides.name)

    # Reusing a link should also return to the home screen on Done.
    find("#openShareCardBtn").click()
    find("#directPathIn").fill(str(slides))
    find("#useFolderBtn").click()
    expect(find("#shareUrlIn")).to_have_value(shares[0]["url"])
    find("#doneShareBtn").click()
    expect(find("#homeView")).to_be_visible()
    assert len(requests) == 1

    # The same slides with write access require a separate, explicit action.
    find("#langBtn").click()
    expect(find("html")).to_have_attribute("lang", "en")
    find("#sharesNavBtn").click()
    find("#directPathIn").fill(str(slides))
    find("#shareAnnotateBtn").click()
    expect(find("#wizStep2")).to_be_visible()
    assert len(requests) == 1
    find("#launchWsBtn").click()
    expect(find("#shareModal")).to_be_visible()
    assert len(requests) == 2 and requests[1]["action"] == "start"
    assert Path(requests[1]["target"]).resolve() == slides
    assert Path(requests[1]["ann"]).resolve() == slides.parent / "annotations"
    expect(find("#shareUrlIn")).to_have_value(shares[1]["url"])
    expect(find("#sharePortIn")).to_be_hidden()
    find("#doneShareBtn").click()

    # Both annotation folders end in "annotations". Only an exact path may reuse a writable link.
    share_recent = find("#recentList").get_by_role("button", name="Share workspace")
    share_recent.click()
    expect(find("#accessModal")).to_be_visible()
    find("#accessRead").click()
    expect(find("#shareUrlIn")).to_have_value(shares[0]["url"])
    find("#doneShareBtn").click()
    share_recent.click()
    find("#accessWrite").click()
    expect(find("#shareModal")).to_be_visible()
    assert len(requests) == 3 and requests[-1]["ann"] == recent["ann"]
    assert requests[-1]["classes"] == recent["classes"]
    expect(find("#shareUrlIn")).to_have_value(shares[2]["url"])
    stopped_id = shares[2]["id"]
    with page.expect_response("**/api/hub/share"):
        find("#stopShareBtn").click()
    expect(find("#shareModal")).to_be_hidden()
    expect(find("#sharesList .ws-card")).to_have_count(2)
    assert requests[-1]["action"] == "stop" and requests[-1]["id"] == stopped_id

    # Selecting a saved server must retain the share intent and remote path.
    find("#openShareCardBtn").click()
    find("#shareSource").select_option(label=host)
    expect(find("#directPathIn")).to_have_value("/home/student")
    find("#directPathIn").fill("/data/slides")
    find("#useFolderBtn").click()
    expect(find("#shareModal")).to_be_visible()
    assert requests[-1]["target"] == host + ":/data/slides" and not requests[-1].get("ann")
    find("#doneShareBtn").click()

    # Cancelling a share must not turn the next local open into a share.
    find("#openShareCardBtn").click()
    expect(find("#wizStep1")).to_be_visible()
    page.keyboard.press("Escape")
    find("#openLocalBtn").click()
    expect(find("#shareAnnotateBtn")).to_be_hidden()
    find("#directPathIn").fill(str(slides))
    find("#useFolderBtn").click()
    expect(find("#wizStep2")).to_be_visible()
    expect(find("#pinChk")).to_be_visible()
    assert len(requests) == 5


def main():
    engine = os.getenv("PEEK_TEST_BROWSER", "chromium")
    server = Path(__file__).resolve().parents[1] / "peek_server.py"
    with sync_playwright() as playwright, temporary_home() as home:
        slides = home.resolve() / "Study A" / "切片"
        slides.mkdir(parents=True)
        Image.new("RGB", (80, 50), "steelblue").save(slides / "slide.png")
        with playwright[engine].launch(env=dict(os.environ)) as browser:
            page = browser.new_page(locale="zh-CN", service_workers="block")
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            with subprocess.Popen([sys.executable, str(server), "--hub"], cwd=home, stdout=subprocess.PIPE,
                                  encoding="utf-8") as hub:
                try:
                    exercise(page, ready_url(hub), slides)
                    assert not errors, errors
                finally:
                    page.close()
                    hub.terminate()
                    hub.wait(timeout=10)
    print(f"Share UI test passed on {sys.platform} ({engine})")


if __name__ == "__main__":
    main()
