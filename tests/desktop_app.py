"""Run python tests/desktop_app.py to test --app --no-open and two local workspaces.

Uses the same Playwright dependencies and PEEK_TEST_* options as desktop_smoke.py.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from desktop_smoke import new_page, temporary_home


def launch_app():
    repo = Path(__file__).resolve().parents[1]
    if os.getenv("PEEK_TEST_CLI"):
        command = [os.environ["PEEK_TEST_CLI"]]
    elif os.name == "nt":
        command = ["powershell.exe", "-NoProfile", "-File", str(repo / "peek.ps1")]
    else:
        command = [str(repo / "peek")]
    subprocess.run(command + ["--app", "--no-open"], check=True, timeout=25,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    metadata = Path(os.environ["PEEK_CONFIG_DIR"]) / "hub.json"
    return metadata, json.loads(metadata.read_bytes())["url"]


def exercise(page, home):
    find = page.locator
    viewer = page.frame_locator("#viewerFrame")
    expect(find("#homeView")).to_be_visible()
    expect(find("#openServerBtn")).to_be_visible()
    find("#themeBtn").click()
    expect(find("html")).to_have_css("color-scheme", "dark")
    find("#themeBtn").click()
    for name in ("图像 A", "图像 B"):
        slides = home / name
        slides.mkdir()
        image = slides / (name + ".png")
        Image.new("RGB", (260, 180), "steelblue").save(image)
        find("#openLocalBtn").click()
        find("#directPathIn").fill(str(slides))
        find("#goPathBtn").click()
        expect(find("#wizCrumbs")).to_contain_text(name)
        find("#useFolderBtn").click()
        expect(find("#s2SlidesVal")).to_contain_text(name)
        with page.expect_response("**/api/hub/open", timeout=20000) as opened:
            find("#launchWsBtn").click()
        result = opened.value.json()
        assert result.get("ok"), result
        expect(viewer.locator("#grid .card .name")).to_have_text([image.name], timeout=20000)
        viewer.locator("#wsbtn").click()
        expect(find("#recentList")).to_be_visible()
        expect(find("#recentList")).to_contain_text(name)
    results = find("#recentList .ws-card > .ws-open")
    expect(results).to_have_count(2)
    find("#workspaceSearch").fill("图像 A")
    expect(results).to_have_count(1)
    expect(results).to_contain_text("图像 A")
    find("#resumeViewerBtn").click()
    expect(find("#recentList")).to_be_hidden()


def main():
    engine = os.getenv("PEEK_TEST_BROWSER", "chromium")
    with sync_playwright() as playwright, temporary_home() as home:
        with playwright[engine].launch(env=dict(os.environ)) as browser:
            errors = []
            page = new_page(browser, errors)
            metadata, url = launch_app()
            try:
                page.goto(url)
                exercise(page, home)
                assert not errors, errors
            finally:
                page.goto("about:blank")  # Trigger pagehide and allow the hub to stop its viewer.
                deadline = time.monotonic() + 40
                while metadata.exists() and time.monotonic() < deadline:
                    time.sleep(0.25)
            assert not metadata.exists(), "App hub did not exit after its last window closed"
    print(f"Desktop app test passed on {sys.platform} ({engine})")


if __name__ == "__main__":
    main()
