"""Exercise the actual launchers with a fake share controller. No listener or SSH."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = """
import json, sys
from pathlib import Path
action = sys.argv[sys.argv.index('--share-ctl') + 1]
args = json.loads(sys.argv[sys.argv.index('--share-json') + 1])
Path('request.json').write_text(json.dumps([action, args]))
share = dict(args, id='abcd1234', url='https://example.invalid/s/sample')
print(json.dumps(dict(ok=True, share=share, shares=[share], stopped=['abcd1234'])))
"""


class ShareCLI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.slides = self.root / "slides #1"
        self.slides.mkdir()
        self.request = self.root / "request.json"
        self.sessions = self.root / "sessions.tsv"
        (self.root / "peek_server.py").write_text(CONTROLLER, encoding="utf-8")
        self.env = dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root),
                        PEEK_CONFIG_DIR=str(self.root), PEEK_PYTHON=sys.executable,
                        PEEK_ANNOTATIONS="", PEEK_OUTLINES="", PEEK_CLASSES="", NO_COLOR="1")
        self.launchers = []
        if os.name == "posix":
            self.launchers.append(["bash", str(self.root / "peek")])
        pwsh = "powershell.exe" if os.name == "nt" else shutil.which("pwsh")
        if pwsh:
            self.launchers.append([pwsh, "-NoProfile", "-NonInteractive", "-File", str(self.root / "peek.ps1")])
        for cmd in self.launchers:
            shutil.copy(ROOT / Path(cmd[-1]).name, self.root)

    def invoke(self, cmd, *args):
        return subprocess.run(cmd + list(args), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=15)

    def test_share_last_only_reuses_slides(self):
        self.env.update(PEEK_ANNOTATIONS="default-notes", PEEK_OUTLINES="old-notes", PEEK_CLASSES="Secret")
        self.sessions.write_text(f"1234\t{self.slides}\tprivate-notes\tTumor\n", encoding="utf-8")
        for cmd in self.launchers:
            with self.subTest(launcher=cmd[0]):
                res = self.invoke(cmd, "--share", "--last")
                self.assertEqual(res.returncode, 0, res.stderr)
                action, req = json.loads(self.request.read_text())
                self.assertEqual((action, req["path"], req["ann"]), ("start", str(self.slides), ""))
                self.assertFalse(req.get("classes"))
                self.assertIn("view only", res.stdout)
                self.assertIn("https://example.invalid/s/sample", res.stdout)
                self.assertIn("peek --unshare abcd1234", res.stdout)
                res = self.invoke(cmd, "--share", "-l", "-a", "notes", "--port", "9000")
                self.assertEqual(res.returncode, 0, res.stderr)
                _, req = json.loads(self.request.read_text())
                self.assertEqual((req["ann"], req["port"]), ("notes", 9000))

    def test_bad_requests_never_start_sharing_the_working_directory(self):
        for cmd in self.launchers:
            for args in (("--last",), ("--recent",), ("--last", str(self.slides)),
                         ("--port", "65536"), ("--port", "abc")):
                with self.subTest(launcher=cmd[0], args=args):
                    res = self.invoke(cmd, "--share", *args)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertFalse(self.request.exists())

    def test_explicit_folder_and_targeted_stop(self):
        for cmd in self.launchers:
            with self.subTest(launcher=cmd[0]):
                res = self.invoke(cmd, "--share", str(self.slides))
                self.assertEqual(res.returncode, 0, res.stderr)
                _, req = json.loads(self.request.read_text())
                self.assertEqual(req["path"], str(self.slides))
                res = self.invoke(cmd, "--unshare", "abcd1234")
                self.assertEqual(res.returncode, 0, res.stderr)
                action, req = json.loads(self.request.read_text())
                self.assertEqual((action, req["id"], req["all"]), ("stop", "abcd1234", False))


if __name__ == "__main__":
    unittest.main()
