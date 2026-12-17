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
                            "measurements": {"area_um2": 88500.0, "mean_prob": 0.964},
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
            self.assertEqual(detail["bbox"] if "bbox" in detail else len(detail["rings"]), 1)

            # Hiding ModelA clears the ranked ROI list
            s_hidden = base64.urlsafe_b64encode(json.dumps({"o": ids, "h": ["ModelA", "Pen ref"]}).encode()).decode().rstrip("=")
            res_hidden = app.ov_items("slide.png", s_hidden)
            self.assertEqual(res_hidden["total"], 0)
            self.assertEqual(res_hidden["items"], [])


if __name__ == "__main__":
    unittest.main()
