"""Build the self-contained Peek service. Run with the desktop Python environment."""
import argparse
import base64
import hashlib
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
HASHES = {
    "openseadragon.min.js": "7fdfdc04f10db24346c574104d74d442dadc80881912b3447d695397c629dc0c",
    "polygon-clipping.umd.min.js": "7f8619e84a86ce8dd400c9b50430e9c8cf8f26027b19eeb479f109f5c1a9d688",
}


def bundle_scripts(source, cache):
    """Embed the two pinned viewer dependencies in the local and SSH copy."""
    urls = re.findall(r'<script defer src="(https://cdn.jsdelivr.net/[^"]+)">', source)
    assert len(urls) == len(HASHES)
    for url in urls:
        target = cache / url.split("/")[-1]
        if not target.is_file():
            subprocess.run(["curl", "-fsSL", "--retry", "3", url, "-o", str(target)], check=True)
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != HASHES[target.name]:
            raise ValueError("Unexpected contents for " + target.name)
        source = source.replace(url, "data:text/javascript;base64," + base64.b64encode(data).decode())
    return source


def build(out, cache):
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        server = work / "peek_server.py"
        source = (ROOT / "peek_server.py").read_text(encoding="utf-8")
        server.write_text(bundle_scripts(source, cache or work), encoding="utf-8")
        args = [
            sys.executable, "-m", "PyInstaller", "--onedir", "--noconfirm", "--noupx",
            "--name", "peek-core", "--workpath", str(work / "build"), "--specpath", tmp,
            "--distpath", str(work / "dist"), "--log-level", "WARN",
            "--add-data", f"{ROOT / 'peek_hub.html'}:.", "--add-data", f"{server}:.",
            "--collect-all", "openslide_bin", "--collect-all", "imagecodecs",
            "--collect-submodules", "numcodecs", "--collect-submodules", "zarr",
            "--copy-metadata", "tifffile", "--copy-metadata", "zarr",
        ]
        if sys.platform == "win32":
            args += ["--icon", str(ROOT / "peek.ico")]
        subprocess.run(args + [str(server)], check=True, cwd=work)
        import shutil
        shutil.copytree(work / "dist" / "peek-core", out / "core", symlinks=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, help="New package directory")
    parser.add_argument("--js", type=Path, help="Directory containing pinned viewer scripts for offline builds")
    args = parser.parse_args()
    build(args.output.resolve(), args.js)
