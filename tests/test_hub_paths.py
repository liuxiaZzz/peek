"""Folder navigation tests. The SSH command loop runs locally over pipes."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peek_server as server


class HubPaths(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name).resolve()
        self.slides = self.home / "media" / "External Drive" / "研究组's data" / "peek_hub" / "slides"
        self.slides.mkdir(parents=True)
        (self.slides / "sample.SVS").touch()
        (self.slides / "sample.geojson").touch()
        (self.slides / "next").mkdir()
        env = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def assertSlides(self, data, folder):
        self.assertEqual(data["pwd"], str(folder))
        self.assertEqual(data["parent"], str(folder.parent))
        self.assertEqual(data["dirs"], ["next"])
        self.assertEqual((data["n_img"], data["n_geo"]), (1, 1))

    def test_local_absolute_path(self):
        self.assertSlides(server._hub_local_ls(str(self.slides)), self.slides)
        self.assertEqual(server._hub_local_ls("")["pwd"], str(self.home))

    def test_local_failure_does_not_redirect_or_create(self):
        missing = self.home / "missing"
        with self.assertRaises(FileNotFoundError):
            server._hub_local_ls(str(missing))
        with self.assertRaises(FileNotFoundError):
            server._hub_local_ls(str(missing), "work")
        self.assertFalse(missing.exists())
        self.assertFalse((self.home / "work").exists())
        with self.assertRaises(server.HubPathError):
            server._hub_local_ls(str(self.slides), "../other")

    @unittest.skipUnless(os.name == "posix", "The remote shell runs on POSIX")
    def test_remote_loop_and_local_symlink(self):
        alias = self.home / "shortcut"
        alias.symlink_to(self.slides, target_is_directory=True)
        self.assertSlides(server._hub_local_ls(str(alias)), alias)
        with subprocess.Popen(["/bin/sh", "-c", server.HUB_REMOTE_LOOP], cwd=self.home,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            def ls(path, new=""):
                return server._hub_remote_ls(proc, str(path), new)

            try:
                self.assertSlides(ls(str(self.slides) + "/"), self.slides)
                self.assertSlides(ls("~/shortcut"), alias)
                for path, new, code in [(self.home / "missing", "work", "ENOENT"),
                                        (self.slides / "sample.SVS", "", "ENOTDIR"),
                                        (self.slides, "sample.SVS", "EMKDIR"),
                                        (self.slides, "..", "EINVAL")]:
                    with self.subTest(path=path, mkdir=new):
                        with self.assertRaises(server.HubPathError) as ctx:
                            ls(path, new)
                        self.assertEqual(ctx.exception.code, code)
                        # The next request must still get its own reply.
                        self.assertSlides(ls(self.slides), self.slides)
                self.assertFalse((self.home / "work").exists())
                self.assertFalse((self.home / "missing").exists())
                created = ls(alias, "标注's folder")
                self.assertEqual(created["pwd"], str(alias / "标注's folder"))
                self.assertTrue((self.slides / "标注's folder").is_dir())
                if os.geteuid() != 0:
                    self.slides.chmod(0o555)
                    self.assertIn("next", ls(self.slides)["dirs"])
                    self.slides.chmod(0o000)
                    with self.assertRaises(server.HubPathError) as ctx:
                        ls(self.slides)
                    self.assertEqual(ctx.exception.code, "EACCES")
            finally:
                self.slides.chmod(0o755)
                proc.stdin.close()


if __name__ == "__main__":
    unittest.main()
