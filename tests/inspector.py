"""Exercise the inspector with synthetic GeoJSON. Uses desktop_smoke's offline browser setup."""
import json
import os
import re

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from desktop_smoke import new_page, peek_server, server_url, temporary_home


LABEL = "1. Top-4 Cuts: #4 Tumor | 91.4k um2 | score 0.997"
STEM = "01_Example__Slide-01-OME_TIFF-Export-01"


def region(x, label, name, measurements=None, kind="detection"):
    props = {"classification": {"name": label}, "name": name, "objectType": kind}
    if measurements is not None:
        props["measurements"] = measurements
    ring = [[x, 80], [x + 100, 80], [x + 100, 160], [x, 160], [x, 80]]
    return {"type": "Feature", "properties": props, "geometry": {"type": "Polygon", "coordinates": [ring]}}


def fixtures(home):
    slide = home / (STEM + ".png")
    Image.new("RGB", (1200, 800), "steelblue").save(slide)
    ref = home / (STEM + "__marks_1_delivery_top4_50to100k.geojson")
    top = region(80, LABEL, "Top-4 Tumor", {"Area (mm²)": 0.0914, "score": "0.997", "rank": 4, "Cells": 17})
    # Keep conflicting metadata to verify that measurements win before and after copying.
    top["properties"].update(mean_prob=0.5, area_um2=50000)
    ref.write_text(json.dumps({"type": "FeatureCollection", "features": [
        top,
        region(280, "1. Top-4 Cuts: #3 Tumor | 85.1k um2 | score 0.984", "Top-4 Tumor"),
        region(480, "1. Top-4 Cuts: #2 Tumor | 72.3k um2 | score 0.971", "Top-4 Tumor"),
        region(680, "Other", "Unscored"),
    ]}), encoding="utf-8")
    working = home / "annotations" / (STEM + ".geojson")
    working.parent.mkdir()
    working.write_text(json.dumps({"type": "FeatureCollection", "features": [
        region(880, "Stroma", "Measured", {"score": 0}, kind="annotation"),
        region(1080, "Stroma", "Manual", kind="annotation"),
    ]}), encoding="utf-8")
    return slide, ref, working


def check_metrics(row):
    score, area = row.locator(".score"), row.locator(".metric-area")
    expect(score).to_be_visible()
    expect(score).to_have_text("0.997")
    expect(area).to_be_visible()
    expect(area).to_have_text(re.compile(r"91(?:[,\s]?400|\.4k)\s*[µμ]m²"))


def check_width(panel):
    overflow = panel.locator(".panel-scroll:visible, .selection:visible, .ovcl:visible").evaluate_all("""nodes =>
        nodes.filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.id || n.className)""")
    assert not overflow, overflow
    clipped = panel.locator(".metric-area:visible, .score:visible").evaluate_all("""nodes =>
        nodes.filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 1).map(n => n.textContent)""")
    assert not clipped, clipped


def exercise(page, url, ref, working):
    original = ref.read_bytes()
    find = page.locator
    page.goto(url)
    expect(find("#osd canvas").first).to_be_visible()
    if not find("#ovp").is_visible():
        find("#layerbtn").click()
    find('[data-tab="ov"]').click()
    target = find(f'button[data-locate="{LABEL}"]')
    check_metrics(target)
    expect(find("#ovSettings")).to_be_hidden()
    find("#ovAdjust").click()
    expect(find("#ovOp")).to_be_visible()
    find("#ovAdjust").click()
    expect(find("#ovSettings")).to_be_hidden()
    # A label may be the only source of a score.
    third = find('button[data-locate*="#3 Tumor"]')
    expect(third.locator(".score")).to_have_text("0.984")
    expect(find('button[data-locate="Other"] .score:visible')).to_have_count(0)
    expect(target.locator(".cn")).to_contain_text("Tumor")
    expect(target.locator(".cn")).not_to_contain_text("|")
    target.click()
    selection = find("#ovsel")
    check_metrics(selection)
    expect(selection.locator(".selection-title")).to_contain_text("Tumor")
    compact = selection.inner_text()
    for raw in (LABEL, "Reference object (read-only)", ref.name):
        assert raw not in compact, compact
    details = selection.locator("details summary")
    details.click()
    expanded = selection.inner_text()
    assert ref.name in expanded and "Cells" in expanded, expanded
    details.click()

    # The ranked list should agree with the class and the selection.
    third.click()
    expect(selection.locator(".score")).to_have_text("0.984")
    ranked = find("button.ovroir").filter(has_text="0.997")
    expect(ranked).to_be_hidden()
    find("#ovrois > summary").click()
    check_metrics(ranked)
    ranked.click()
    check_metrics(selection)
    for _ in range(4):
        find("#inspectorResize").press("Shift+ArrowRight")
    assert find("#ovp").bounding_box()["width"] < 300
    check_width(find("#ovp"))
    find('[data-tab="an"]').click()
    expect(selection).to_be_hidden()
    expect(find("#annewcls")).to_be_hidden()
    find("#newClassToggle").click()
    expect(find("#annewcls")).to_be_visible()
    find("#newClassToggle").click()
    expect(find("#annewcls")).to_be_hidden()
    measured = find("#anlist .anr").filter(has_text="Measured")
    manual = find("#anlist .anr").filter(has_text="Manual")
    expect(measured.locator(".score")).to_have_text("0.000")
    expect(manual.locator(".score:visible")).to_have_count(0)
    expect(manual.locator(".metric-area")).to_contain_text("px²")
    measured.locator("button.locate").click()
    expect(find("#ansel .score")).to_have_text("0.000")
    manual.locator("button.locate").click()
    expect(find("#ansel .selection-title")).to_contain_text("Manual")
    expect(find("#ansel .score:visible")).to_have_count(0)
    manual.locator("[data-vis]").click()
    expect(manual.locator("[data-vis]")).not_to_be_checked()
    manual.locator("button.locate").click()
    expect(manual.locator("[data-vis]")).not_to_be_checked()
    expect(find("#ansel .selection-title")).to_contain_text("Manual")
    expect(find("#annewcls")).to_be_hidden()
    check_width(find("#ovp"))

    # Copy once, verify the working data survives a reload and the original file is untouched.
    find('[data-tab="ov"]').click()
    expect(find("#ansel")).to_be_hidden()
    target.click()
    with page.expect_response("**/api/an/save") as saved:
        selection.locator(".copyrow button").click()
    assert saved.value.json()["ok"]
    check_metrics(find("#ansel"))
    check_width(find("#ovp"))
    features = json.loads(working.read_bytes())["features"]
    assert len(features) == 3
    props = features[-1]["properties"]
    assert props["measurements"]["score"] == "0.997" and props["mean_prob"] == 0.5
    page.reload()
    find('[data-tab="an"]').click()
    copied = find("#anlist .anr").filter(has_text="0.997")
    check_metrics(copied)
    expect(find("#anlist .anr")).to_have_count(3)
    assert ref.read_bytes() == original


def main():
    engine = os.getenv("PEEK_TEST_BROWSER", "chromium")
    with sync_playwright() as pw, temporary_home() as home:
        slide, ref, working = fixtures(home)
        app = peek_server.App(slide)
        app.set_outline_dir(working.parent)
        with server_url(app, slide) as url, pw[engine].launch(env=dict(os.environ)) as browser:
            errors = []
            exercise(new_page(browser, errors), url, ref, working)
            assert not errors, errors
    print(f"Inspector tests passed ({engine})")


if __name__ == "__main__":
    main()
