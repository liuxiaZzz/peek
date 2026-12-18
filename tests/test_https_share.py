"""End-to-end security, sandbox, TLS and daemon lifecycle tests for HTTPS sharing."""
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import peek_server as server


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_303(self, req, fp, code, msg, headers):
        return fp

    http_error_302 = http_error_301 = http_error_307 = http_error_308 = http_error_303


class HTTPSShareTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.conf = self.home / "peek-conf"
        self.ssh_cfg = self.home / "ssh_config"
        self.ssh_cfg.touch()
        self.slides = self.home / "secret_parent" / "batch_slides"
        self.ann = self.home / "secret_parent" / "student_annotations"
        self.outside = self.home / "secret_parent" / "private_lab_data"
        self.slides.mkdir(parents=True)
        self.outside.mkdir(parents=True)
        Image.new("RGB", (320, 240), "steelblue").save(self.slides / "slide_01.png")
        Image.new("RGB", (200, 200), "crimson").save(self.outside / "confidential.png")

        env = patch.dict(
            os.environ,
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            PEEK_CONFIG_DIR=str(self.conf),
            PEEK_SHARE_BIND="127.0.0.1",
            PEEK_SSH_CONFIG=str(self.ssh_cfg),
            PEEK_PYTHON=sys.executable,
            SSH_CONNECTION="172.18.10.5 54321 172.18.254.225 22",
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._stop_all_daemons)

    def _stop_all_daemons(self):
        try:
            server._share_ctl("stop", {"all": True})
        except Exception:
            pass

    def _https_opener(self):
        ctx = ssl._create_unverified_context()
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx),
            _NoRedirect(),
        )

    def test_desktop_and_share_start_do_not_wait_for_dns(self):
        with patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS")), \
                patch.object(socket, "gethostbyname_ex", side_effect=AssertionError("DNS")):
            primary, hosts, sans = server._share_detect_hosts("slides.example.org")
            self.assertEqual(primary, "slides.example.org")
            self.assertIn("172.18.254.225", hosts)
            self.assertIn(primary, sans)
            with server.PeekHTTPServer(("127.0.0.1", 0), None) as hub:
                self.assertEqual(hub.server_name, "127.0.0.1")
                self.assertGreater(hub.server_port, 0)
            with server.ShareTLSServer(("127.0.0.1", 0), None, None) as listener:
                self.assertGreater(listener.server_port, 0)

    def test_tls_auth_sandbox_and_daemon_lifecycle(self):
        if os.name == "posix":
            os.symlink(self.outside / "confidential.png", self.slides / "escape_link.png")

        res = server._share_ctl("start", {
            "path": str(self.slides),
            "ann": str(self.ann),
            "classes": "Tumor,Stroma",
        })
        self.assertTrue(res["ok"], res)
        share = res["share"]
        port = share["port"]
        # SSH_CONNECTION server IP should be prioritized automatically
        self.assertIn("https://172.18.254.225:", share["url"])
        self.assertTrue((self.conf / "tls" / "key.pem").is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.conf / "tls" / "key.pem").stat().st_mode), 0o600)

        # Re-starting the same workspace reuses the running background daemon
        again = server._share_ctl("start", {"path": str(self.slides), "ann": str(self.ann)})
        self.assertTrue(again["ok"] and again.get("reused"))
        self.assertEqual(again["share"]["id"], share["id"])

        # 1) Plain HTTP on the same port redirects cleanly (308) to https://
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/s/test", headers={"Host": f"127.0.0.1:{port}"})
        r_http = c.getresponse()
        self.assertEqual(r_http.status, 308)
        self.assertEqual(r_http.getheader("Location"), f"https://127.0.0.1:{port}/s/test")
        c.close()

        # 2) Stalled raw TCP client must NOT block other HTTPS connections
        stalled = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(stalled.close)

        opener = self._https_opener()
        base = f"https://127.0.0.1:{port}"

        # 3) Unauthenticated requests are blocked (403) without leaking paths
        with self.assertRaises(urllib.error.HTTPError) as e_root:
            opener.open(base + "/", timeout=5)
        self.assertEqual(e_root.exception.code, 403)
        e_root.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as e_api:
            opener.open(base + "/api/list?p=", timeout=5)
        self.assertEqual(e_api.exception.code, 403)
        e_api.exception.close()

        # 4) Capability URL exchanges secret link for port-scoped Secure HttpOnly cookie
        tok_path = urllib.parse.urlparse(share["url"]).path
        r_login = opener.open(base + tok_path, timeout=5)
        self.assertEqual(r_login.status, 303)
        self.assertEqual(r_login.headers.get("Location"), "/")
        self.assertEqual(r_login.headers.get("Referrer-Policy"), "no-referrer")
        set_cookie = r_login.headers.get("Set-Cookie") or ""
        r_login.close()
        self.assertIn(f"peek_share_{port}=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        def authed_read(path, data=None, origin=base):
            headers = {"Cookie": cookie_pair}
            if data is not None:
                headers["Content-Type"] = "application/json"
                if origin is not None:
                    headers["Origin"] = origin
            req = urllib.request.Request(base + path, data=data, headers=headers)
            with opener.open(req, timeout=5) as resp:
                return resp.read()

        # 5) Viewer HTML & APIs never leak full server filesystem paths
        page_html = authed_read("/").decode("utf-8")
        self.assertNotIn(str(self.home), page_html)
        self.assertIn('"locked": true', page_html)

        listing = json.loads(authed_read("/api/list?p=").decode("utf-8"))
        self.assertNotIn(str(self.home), json.dumps(listing))
        self.assertEqual(listing["root"], "batch_slides")

        an_state = json.loads(authed_read("/api/an/get?p=slide_01.png").decode("utf-8"))
        self.assertNotIn(str(self.home), json.dumps(an_state))
        self.assertEqual(an_state["dir"], "student_annotations")

        # 6) Sandbox blocks directory escape, symlink escape, and changing annotation directory
        for blocked in ("/api/list?p=..", "/api/thumb?p=../private_lab_data/confidential.png", "/api/an/dirs"):
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                authed_read(blocked)
            self.assertEqual(ctx_err.exception.code, 403, blocked)
            ctx_err.exception.close()

        if os.name == "posix":
            with self.assertRaises(urllib.error.HTTPError) as sym_err:
                authed_read("/api/thumb?p=escape_link.png")
            self.assertEqual(sym_err.exception.code, 403)
            sym_err.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as setdir_err:
            authed_read("/api/an/dir", json.dumps({"dir": str(self.outside), "mkdir": True}).encode())
        self.assertEqual(setdir_err.exception.code, 403)
        setdir_err.exception.close()

        # 7) Cross-origin POST is blocked; same-origin annotation save writes only to locked folder
        payload = json.dumps({
            "p": "slide_01.png",
            "ver": "",
            "shift": [0, 0],
            "items": [{
                "id": "poly-1",
                "cls": "Tumor",
                "color": "#e0262b",
                "name": "",
                "polys": [[[[10, 10], [80, 10], [80, 80], [10, 10]]]],
            }],
        }).encode("utf-8")
        with self.assertRaises(urllib.error.HTTPError) as csrf_err:
            authed_read("/api/an/save", payload, origin="https://evil.example")
        self.assertEqual(csrf_err.exception.code, 403)
        csrf_err.exception.close()

        saved = json.loads(authed_read("/api/an/save", payload).decode("utf-8"))
        self.assertTrue(saved["ok"] and saved["count"] == 1)
        self.assertTrue((self.ann / "slide_01.geojson").is_file())

        # Preset classes cannot be deleted by a student in locked mode
        cls_res = json.loads(authed_read("/api/an/project", json.dumps({"classes": ["NewClass"]}).encode()))
        cls_names = [c["name"] for c in cls_res["classes"]]
        self.assertIn("Tumor", cls_names)
        self.assertIn("Stroma", cls_names)
        self.assertIn("NewClass", cls_names)

        # 8) Rotating the link invalidates the old cookie/link immediately
        rot = server._share_ctl("rotate", {"id": share["id"]})
        self.assertTrue(rot["ok"])
        self.assertNotEqual(rot["share"]["url"], share["url"])
        with self.assertRaises(urllib.error.HTTPError) as old_err:
            authed_read("/api/list?p=")
        self.assertEqual(old_err.exception.code, 403)
        old_err.exception.close()

        new_tok_path = urllib.parse.urlparse(rot["share"]["url"]).path
        with opener.open(f"https://127.0.0.1:{rot['share']['port']}{new_tok_path}", timeout=5) as r_new:
            self.assertEqual(r_new.status, 303)

        # 9) Brute-force rate limiting triggers 429 after repeated bad tokens
        codes = []
        for i in range(15):
            try:
                opener.open(f"https://127.0.0.1:{rot['share']['port']}/s/wrong-{i}", timeout=5).close()
            except urllib.error.HTTPError as err:
                codes.append(err.code)
                err.close()
        self.assertIn(429, codes)

        # 10) Stopping the share shuts down the daemon cleanly
        stopped = server._share_ctl("stop", {"id": share["id"]})
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["shares"], [])

    def test_file_does_not_share_its_parent(self):
        image = str(self.slides / "slide_01.png")
        result = server._share_ctl("start", {"path": image})
        self.assertEqual(result.get("code"), "ENOTDIR")
        self.assertEqual(server._share_ctl("list")["shares"], [])
        with self.assertRaisesRegex(RuntimeError, "folder"):
            server._build_shared_app(image)

    def test_view_only_share_blocks_saving(self):
        res = server._share_ctl("start", {"path": str(self.slides), "ann": ""})
        self.assertTrue(res["ok"], res)
        share = res["share"]
        opener = self._https_opener()
        base = f"https://127.0.0.1:{share['port']}"
        with opener.open(base + urllib.parse.urlparse(share["url"]).path, timeout=5) as r_login:
            cookie_pair = (r_login.headers.get("Set-Cookie") or "").split(";", 1)[0]

        payload = json.dumps({"p": "slide_01.png", "items": []}).encode("utf-8")
        req = urllib.request.Request(
            base + "/api/an/save",
            data=payload,
            headers={"Cookie": cookie_pair, "Content-Type": "application/json", "Origin": base},
        )
        with self.assertRaises(urllib.error.HTTPError) as err:
            opener.open(req, timeout=5)
        self.assertEqual(err.exception.code, 403)
        err.exception.close()

    @unittest.skipUnless(os.name == "posix", "POSIX SSH stand-in and CLI test")
    def test_hub_remote_ssh_share_and_cli(self):
        remote_home = self.home / "remote_home"
        remote_conf = remote_home / ".config" / "peek"
        remote_home.mkdir()
        self.ssh_cfg.write_text("Host flame\n  HostName 172.18.254.225\n  User shibo\n", encoding="utf-8")

        ssh_bin = self.home / "ssh"
        ssh_bin.write_text(f"""#!/bin/sh
for last do :; done
echo connected >> "{self.home}/connections"
export HOME="{remote_home}"
export PEEK_CONFIG_DIR="{remote_conf}"
export SSH_CONNECTION="172.18.10.5 54321 172.18.254.225 22"
exec /bin/sh -c "$last"
""", encoding="utf-8")
        ssh_bin.chmod(0o700)

        env = dict(os.environ, PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        hub = subprocess.Popen(
            [sys.executable, str(ROOT / "peek_server.py"), "--hub"],
            stdout=subprocess.PIPE, cwd=self.home, text=True, env=env
        )
        try:
            ready = hub.stdout.readline().split()
            self.assertEqual(ready[0], "PEEK_HUB_READY")

            def hub_api(endpoint, **data):
                url = ready[1].replace("/?", "/api/hub/" + endpoint + "?")
                body = json.dumps(data).encode("utf-8") if data else None
                with urllib.request.urlopen(url, body, timeout=20) as resp:
                    return json.load(resp)

            self.assertTrue(hub_api("connect", host="flame")["ok"])
            self.assertTrue(hub_api("ls", host="flame", path=str(self.slides))["ok"])
            started = hub_api("share", action="start", target=f"flame:{self.slides}", ann=str(self.ann), classes="Tumor")
            self.assertTrue(started["ok"], started)
            self.assertEqual((self.home / "connections").read_text().splitlines(), ["connected"])
            self.assertEqual(started["share"]["host"], "flame")
            self.assertIn("https://172.18.254.225:", started["share"]["url"])
            self.assertTrue((remote_conf / "peek_share_server.py").is_file())

            st = hub_api("state")
            self.assertEqual(len(st["shares"]), 1)
            self.assertEqual(st["shares"][0]["id"], started["share"]["id"])

            # Verify CLI `peek --shares flame` and `peek --unshare all flame`
            out_list = subprocess.check_output(
                ["bash", str(ROOT / "peek"), "--shares", "flame"], text=True, env=env, timeout=15
            )
            self.assertIn(started["share"]["id"], out_list)

            stopped = hub_api("share", action="stop", host="flame", id=started["share"]["id"])
            self.assertTrue(stopped["ok"])
            self.assertEqual(hub_api("state")["shares"], [])
        finally:
            PEEK_REM = str(remote_conf)
            try:
                with patch.dict(os.environ, PEEK_CONFIG_DIR=PEEK_REM):
                    server._share_ctl("stop", {"all": True})
            except Exception:
                pass
            hub.send_signal(signal.SIGINT)
            hub.wait(timeout=10)
            hub.stdout.close()


if __name__ == "__main__":
    unittest.main()
