"""Native windows share the Hub, and only explicitly linked windows share a viewer."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
LEFT, RIGHT, THIRD = ("a" * 32, "b" * 32, "c" * 32)


class MultiWindowTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.slides = self.home / "Slides"
        self.slides.mkdir()
        Image.new("RGB", (96, 64), "pink").save(self.slides / "sample.png")
        config = self.home / "ssh-config"
        config.touch()
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   PEEK_CONFIG_DIR=str(self.home / ".peek"), PEEK_SSH_CONFIG=str(config),
                   PEEK_PYTHON=sys.executable, SSH_CONNECTION="",
                   PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        self.hub = subprocess.Popen([sys.executable, str(ROOT / "peek_server.py"), "--hub"],
                                    env=env, cwd=self.home, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.shutdown)
        ready, url = self.hub.stdout.readline().split()
        self.assertEqual(ready, "PEEK_HUB_READY")
        self.base = urlsplit(url)

    def shutdown(self):
        self.hub.terminate()
        self.hub.wait(timeout=10)
        self.hub.stdout.close()

    def call(self, port, path, data=None, headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            body = json.dumps(data) if data is not None else None
            conn.request("POST" if body is not None else "GET", path, body, headers or {})
            response = conn.getresponse()
            html = response.getheader("Content-Type", "").startswith("text/html")
            payload = response.read() if html else json.load(response)
            self.assertEqual(response.status, 200, payload)
            return payload
        finally:
            conn.close()

    def api(self, wid, endpoint, **data):
        url = "/api/hub/" + endpoint + "?" + self.base.query
        headers = {"X-Peek-Window": wid} if wid else {}
        if endpoint == "bye" and wid:
            url += "&w=" + wid
            headers = {}  # A native close is not a pagehide beacon.
        return self.call(self.base.port, url, None if endpoint == "state" else data, headers)

    def assert_stopped(self, port):
        with socket.socket() as sock:
            sock.settimeout(1)
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0)

    def test_switch_and_close_independently(self):
        first = self.api(LEFT, "open", target=str(self.slides), ann=str(self.home / "annotations"))
        port = urlsplit(first["url"]).port
        self.assertIsNone(self.api(RIGHT, "state")["active"])
        self.assertIsNone(self.api("", "state")["active"])
        path = "group 1/切片 #3 & 4.png"
        ticket = self.api(LEFT, "fork", path=path)["ticket"]
        self.assertRegex(ticket, r"^[0-9a-f]{32}$")
        joined = self.api(RIGHT, "join", ticket=ticket)
        self.assertEqual(joined["path"], path)
        self.assertEqual(joined["sourceWindow"], LEFT)
        self.assertEqual(joined["active"], self.api(LEFT, "state")["active"])
        self.assertFalse(self.api(THIRD, "join", ticket=ticket)["ok"])
        self.assertIsNone(self.api(THIRD, "state")["active"])
        # Stale edits cannot silently replace another window's saved annotation.
        polygon = {"id": "a", "polys": [[[[0, 0], [20, 10], [10, 20], [0, 0]]]]}
        save = {"p": "sample.png", "items": [polygon], "ver": ""}
        self.assertTrue(self.call(port, "/api/an/save", save)["ok"])
        self.assertTrue(self.call(port, "/api/an/save", save)["conflict"])
        self.assertFalse(self.api(LEFT, "open", target=str(self.home / "missing"))["ok"])
        self.assertEqual(self.api(LEFT, "state")["active"]["url"], first["url"])
        second = self.api(LEFT, "open", target=str(self.home))
        self.assertNotEqual(first["url"], second["url"])
        self.api("", "bye", cid="inactive-tab")
        self.assertEqual(self.api(RIGHT, "state")["active"]["url"], first["url"])
        self.assertEqual(self.call(port, "/api/an/get?p=sample.png")["items"][0]["id"], "a")
        self.api(LEFT, "bye")
        self.assert_stopped(urlsplit(second["url"]).port)
        self.assertFalse(self.api(LEFT, "open", target=str(self.slides))["ok"])
        self.assertIsNone(self.api(RIGHT, "session", action="stop")["active"])
        self.assert_stopped(port)

    def test_pending_handoff_outlives_source(self):
        first = self.api(LEFT, "open", target=str(self.slides))
        self.assertFalse(self.api(RIGHT, "fork", path="sample.png")["ok"])
        self.assertFalse(self.api(LEFT, "fork", path="../other.png")["ok"])
        ticket = self.api(LEFT, "fork", path="")["ticket"]
        self.api(LEFT, "bye")
        with ThreadPoolExecutor(max_workers=2) as pool:
            windows = [RIGHT, THIRD]
            replies = list(pool.map(lambda wid: self.api(wid, "join", ticket=ticket), windows))
        winners = [(wid, reply) for wid, reply in zip(windows, replies) if reply["ok"]]
        self.assertEqual(len(winners), 1)
        winner, joined = winners[0]
        self.assertEqual(joined["active"]["url"], first["url"])
        port = urlsplit(first["url"]).port
        self.assertTrue(self.call(port, "/api/list?p="))
        self.api(winner, "bye")
        self.assert_stopped(port)

    def test_comparison_inherits_then_detaches_annotation_folder(self):
        active = self.api(LEFT, "open", target=str(self.slides))
        port = urlsplit(active["url"]).port

        def view(wid, path, data=None):
            return self.call(port, path, data, {"X-Peek-View": wid})

        left_dir, right_dir = self.home / "labels A", self.home / "labels B"
        self.call(port, f"/?w={LEFT}")
        self.assertTrue(view(LEFT, "/api/an/dir", {"dir": str(left_dir), "mkdir": True})["ok"])
        ticket = self.api(LEFT, "fork", path="sample.png")["ticket"]
        joined = self.api(RIGHT, "join", ticket=ticket)
        self.call(port, f"/?w={RIGHT}&from={joined['sourceWindow']}")
        self.assertEqual(view(RIGHT, "/api/an/get?p=sample.png")["dir"], str(left_dir))
        self.assertTrue(view(RIGHT, "/api/an/dir", {"dir": str(right_dir), "mkdir": True})["ok"])
        for wid, folder in [(LEFT, left_dir), (RIGHT, right_dir)]:
            self.assertEqual(view(wid, "/api/an/get?p=sample.png")["dir"], str(folder))
            polygon = {"id": wid, "polys": [[[[0, 0], [20, 10], [10, 20], [0, 0]]]]}
            save = view(wid, "/api/an/save", {"p": "sample.png", "items": [polygon], "ver": ""})
            self.assertTrue(save["ok"])
            saved = json.loads((folder / "sample.geojson").read_bytes())
            self.assertEqual(saved["features"][0]["id"], wid)
        self.api(RIGHT, "bye")
        self.assertEqual(view(LEFT, "/api/an/get?p=sample.png")["items"][0]["id"], LEFT)
        self.api(LEFT, "bye")
        self.assert_stopped(port)

    @unittest.skipUnless(os.name == "posix", "The SSH stand-in uses a POSIX shell")
    def test_each_browser_retains_its_ssh_connection(self):
        ssh = self.home / "ssh"
        ssh.write_text('#!/bin/sh\necho call >> "$HOME/calls"\nfor last do :; done\nexec /bin/sh -c "$last"\n')
        ssh.chmod(0o700)
        for wid in (LEFT, RIGHT):
            self.assertTrue(self.api(wid, "connect", host="sample.invalid")["ok"])
        self.assertTrue(self.api(LEFT, "ls", host="sample.invalid", path=".")["ok"])
        self.api(LEFT, "bye")
        self.assertTrue(self.api(RIGHT, "ls", host="sample.invalid", path=".")["ok"])
        self.api(RIGHT, "bye")
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["call", "call"])


if __name__ == "__main__":
    unittest.main()
