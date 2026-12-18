"""Jump to a reference object without changing its class visibility."""
import base64
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peek_server as ps


def feature(name, kind, coordinates):
    return {"type": "Feature", "properties": {"classification": name},
            "geometry": {"type": kind, "coordinates": coordinates}}


class LocateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        Image.new("RGB", (320, 240)).save(Path(folder.name) / "slide.png")
        self.app = ps.App(folder.name, locked=True)
        self.overlay = ps.Overlay("marks", "marks.geojson", 0)
        self.overlay.data = ps.OverlayData([
            feature("Cells", "Point", [10, 12]),
            feature("Guide", "LineString", [[20, 30], [40, 55]]),
            feature("Cells", "MultiPoint", [[80, 90], [200, 140]]),
        ])
        self.overlay.state = "ready"
        self.app.overlays.items["marks"] = self.overlay
        self.style = base64.urlsafe_b64encode(json.dumps({
            "o": ["marks"], "h": ["Cells"], "c": {"Cells": "#ffe033"},
        }).encode()).decode().rstrip("=")

    def locate(self, ci, index=0, **kwargs):
        return self.app.ov_item("slide.png", self.style, "marks", ci=ci, index=index, **kwargs)

    def test_hidden_class_and_individual_pieces(self):
        classes = self.overlay.info()["classes"]
        self.assertEqual([(c["name"], c["count"]) for c in classes], [("Cells", 3), ("Guide", 1)])
        self.assertEqual(self.locate(0)["bbox"], [10, 12, 10, 12])
        self.assertEqual(self.locate(1)["bbox"], [20, 30, 40, 55])
        cell = self.locate(0, 1)
        self.assertEqual((cell["oid"], cell["fi"], cell["ci"], cell["index"], cell["count"]),
                         ("marks", 2, 0, 1, 3))
        self.assertEqual(cell["color"], "#ffe033")
        self.assertEqual(cell["rings"], [{"point": True, "closed": False, "pts": [[80, 90]]}])
        self.assertEqual(self.app.ov_hit("slide.png", self.style, 80, 90, 2), {})
        for ci, index in [(-1, 0), (0, -1), (0, 3), (1, 1), (2, 0)]:
            self.assertEqual(self.locate(ci, index), {})
        self.assertEqual(self.app.ov_item("slide.png", "", "gone", ci=0), {})

    def test_offset_and_copy_only_the_located_polygon(self):
        src = self.app.sources.get(self.app.resolve("slide.png"))
        src.offset = (1000, 2000)
        polys = [[[[1010, 2020], [1030, 2020], [1010, 2040], [1010, 2020]]],
                 [[[1120, 2090], [1170, 2090], [1120, 2140], [1120, 2090]]]]
        self.overlay.data = ps.OverlayData([feature("", "MultiPolygon", polys)])
        obj = self.locate(0, 1, copy_geom=True)
        self.assertEqual(obj["bbox"], [120, 90, 170, 140])
        self.assertEqual(obj["polys"], [[[[120, 90], [170, 90], [120, 140], [120, 90]]]])
        self.assertEqual(obj["rings"][0]["pts"], obj["polys"][0][0])
        original = self.app.ov_item("slide.png", self.style, "marks", fi=0, copy_geom=True)
        self.assertEqual(len(original["polys"]), 2)

    def test_larger_than_ranked_list_limit(self):
        self.overlay.data = ps.OverlayData([feature("Guide", "Point", [i % 320, i // 320]) for i in range(5500)])
        self.assertTrue(self.app.ov_items("slide.png", self.style)["too_many"])
        self.assertEqual(self.locate(0, 5499)["bbox"], [59, 17, 59, 17])

    def test_share_cookie_and_overlay_style(self):
        # The same handler serves the native viewer and cookie-protected share.
        handler = ps.make_handler(self.app, share_token="test-token")
        with ps.PeekHTTPServer(("127.0.0.1", 0), handler) as httpd:
            worker = threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            client = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            try:
                def request(path, headers):
                    client.request("GET", "/api/ov/" + path, headers=headers)
                    response = client.getresponse()
                    return response.status, response.read()

                auth = {"Cookie": f"peek_share_{httpd.server_port}=test-token"}
                base = f"p=slide.png&s={self.style}&oid=marks"
                self.assertEqual(request(f"item?{base}&fi=0", {})[0], 403)
                self.assertEqual(request(f"item?{base}&fi=0", auth)[0], 200)
                endpoint = f"item?{base}&ci=0&i=2"
                self.assertEqual(request(endpoint, {})[0], 403)
                self.assertEqual(request(endpoint, {"Cookie": f"peek_share_{httpd.server_port}=wrong"})[0], 403)
                status, body = request(endpoint, auth)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["bbox"], [200, 140, 200, 140])
                self.assertEqual(request(endpoint.replace("slide.png", "../other.png"), auth)[0], 403)
                self.assertEqual(request(f"item?{base}&ci=bad", auth)[0], 400)
                self.assertEqual(request(f"items?{base}", auth)[0], 200)
                self.assertEqual(request(f"hit?{base}&x=20&y=30", auth)[0], 200)
                self.assertEqual(request(f"tile?{base}&l=9&x=0&y=0", auth)[0], 200)
            finally:
                client.close()
                httpd.shutdown()
                worker.join()


if __name__ == "__main__":
    unittest.main()
