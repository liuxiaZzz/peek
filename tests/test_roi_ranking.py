import base64
import json
import os
import sys
import tempfile
import time
import unittest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import peek_server as ps


class RoiRankingTests(unittest.TestCase):
    def test_measurements_are_preferred_and_zero_score_is_valid(self):
        props = {"mean_prob": 0.999, "area_um2": 100, "rank": 9, "measurements": [
            {"name": "Score", "value": "0"}, {"name": "Area (mm²)", "value": 0.0914},
            {"name": "Rank on slide", "value": 4}]}
        self.assertEqual(ps._extract_roi_metrics(props), (0, 91400, 4))
        for key in ("area_um2", "Area µm²", "Area (μm^2)", "Area: µm^2"):
            self.assertEqual(ps._extract_roi_metrics({key: "321.5"}), (None, 321.5, None))
        self.assertEqual(ps._extract_roi_metrics({"score": True, "mean_prob": "NaN", "area": 123,
                                                  "area_mm2": float("inf")}), (None, None, None))

    def test_selected_part_uses_its_own_area(self):
        outer = [[10, 10], [20, 10], [20, 20], [10, 20], [10, 10]]
        inner = [[12, 12], [15, 12], [15, 15], [12, 15], [12, 12]]
        triangle = [[50, 50], [60, 50], [60, 60]]
        overlay = ps.OverlayData([{
            "geometry": {"type": "MultiPolygon", "coordinates": [[outer, inner], [triangle]]},
            "properties": {"area_um2": 705, "score": 0.9},
        }])
        whole = overlay.describe(0, (0, 0))
        self.assertEqual((whole["area"], whole["area_um2"], whole["partial"]), (141, 705, False))
        for i, expected in enumerate((91, 50)):
            part = overlay.describe(i, (10, 10), single=True)
            self.assertEqual((part["area"], part["area_um2"], part["partial"]), (expected, None, True))
            self.assertEqual(dict(part["props"])["area_um2"], 705)
        cell = ps.OverlayData([{"geometry": {"type": "Polygon", "coordinates": [outer]},
                               "nucleusGeometry": {"type": "Polygon", "coordinates": [inner]}}])
        self.assertEqual(cell.describe(0, (0, 0))["area"], 100)

    def test_single_feature_cell_map_stays_locatable_without_scanning_every_area(self):
        triangle = [[10, 10], [20, 10], [20, 20], [10, 10]]
        overlay = ps.OverlayData([{"geometry": {"type": "MultiPolygon", "coordinates": [[triangle]] * 5001}}])
        count, rows, limited = overlay.roi_items((0, 0), ps.np.array([True]), None, ps.get_style(""), "a", "cells")
        self.assertEqual((count, rows, limited), (5001, [], True))
        self.assertEqual(overlay.describe(5000, (0, 0), single=True)["area"], 50)

    @unittest.skipUnless(ps.tifffile and ps.zarr, "Requires TIFF and Zarr")
    def test_ome_axes_can_have_distinct_pixel_sizes_and_units(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "image.ome.tif")
            ps.tifffile.imwrite(path, ps.np.zeros((32, 32), dtype="uint8"), ome=True,
                                metadata={"PhysicalSizeX": 250, "PhysicalSizeXUnit": "nm",
                                          "PhysicalSizeY": 0.0005, "PhysicalSizeYUnit": "mm"})
            src = ps.TiffPyramidSource(path)
            try:
                self.assertEqual((float(src.props["mpp_x"]), float(src.props["mpp_y"])), (0.25, 0.5))
            finally:
                src.tif.close()

    def test_ranked_roi_items_and_copy_geometry(self):
        with tempfile.TemporaryDirectory() as td:
            img_path = os.path.join(td, "slide.png")
            Image.new("RGB", (400, 400), (240, 220, 235)).save(img_path)

            gj = {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Polygon", "coordinates": [[[20, 20], [80, 20], [80, 80], [20, 80], [20, 20]]]},
                        "properties": {
                            "objectType": "detection",
                            "name": "Tumor",
                            "classification": {"name": "ModelA", "color": [205, 0, 0]},
                            "measurements": {"area_um2": 62000.0, "mean_prob": 0.812},
                        },
                    },
                    {
                        "type": "Feature",
                        "geometry": {"type": "Polygon", "coordinates": [[[120, 120], [220, 120], [220, 220], [120, 220], [120, 120]]]},
                        "properties": {
                            "objectType": "detection",
                            "name": "Tumor",
                            "classification": {"name": "ModelA", "color": [205, 0, 0]},
                            "measurements": {"area_um2": 88500.0, "mean_prob": 0.964, "rank": 1},
                        },
                    },
                    {
                        "type": "Feature",
                        "geometry": {"type": "LineString", "coordinates": [[10, 10], [390, 390]]},
                        "properties": {
                            "objectType": "detection",
                            "classification": {"name": "Pen ref", "color": [255, 255, 255]},
                        },
                    },
                ],
            }
            with open(os.path.join(td, "slide__marks.geojson"), "w", encoding="utf-8") as fh:
                json.dump(gj, fh)

            app = ps.App(td)
            ovs = app.ov_auto("slide.png")
            for _ in range(40):
                ovs = [app.overlays.get(o["id"]).info() for o in ovs]
                if all(o["state"] == "ready" for o in ovs):
                    break
                time.sleep(0.02)

            ids = [o["id"] for o in ovs]
            s = base64.urlsafe_b64encode(json.dumps({"o": ids}).encode()).decode().rstrip("=")
            res = app.ov_items("slide.png", s)
            self.assertFalse(res["too_many"])
            self.assertTrue(res["has_score"])
            # Unscored LineString reference guide is excluded when polygon ROIs exist
            self.assertEqual(res["total"], 2)
            self.assertEqual([it["score"] for it in res["items"]], [0.964, 0.812])
            self.assertEqual([it["area_um2"] for it in res["items"]], [88500.0, 62000.0])

            top = res["items"][0]
            detail = app.ov_item("slide.png", s, top["oid"], top["fi"], copy_geom=True)
            self.assertEqual(detail["name"], "Tumor")
            self.assertEqual(len(detail["polys"]), 1)
            self.assertEqual(len(detail["rings"]), 1)
            hit = app.ov_hit("slide.png", s, 160, 160, 1)
            located = app.ov_item("slide.png", s, top["oid"], ci=0, index=1)
            for row in (top, detail, hit, located):
                self.assertEqual((row["score"], row["area_um2"], row["area"], row["rank"]),
                                 (0.964, 88500, 10000, 1))

            # Copy the selected region and check that source measurements survive a reload.
            app.set_outline_dir(os.path.join(td, "annotations"))
            extra = {"measurements": dict(detail["props"]), "source": "external"}
            result = app.an_save({"p": "slide.png", "items": [{"name": "Tumor", "cls": "Tumor",
                                  "polys": detail["polys"], "extra": extra}]})
            self.assertTrue(result["ok"])
            self.assertEqual(app.an_get("slide.png")["items"][0]["extra"], extra)

            # Hiding ModelA clears the ranked ROI list
            s_hidden = base64.urlsafe_b64encode(json.dumps({"o": ids, "h": ["ModelA", "Pen ref"]}).encode()).decode().rstrip("=")
            res_hidden = app.ov_items("slide.png", s_hidden)
            self.assertEqual(res_hidden["total"], 0)
            self.assertEqual(res_hidden["items"], [])


if __name__ == "__main__":
    unittest.main()
