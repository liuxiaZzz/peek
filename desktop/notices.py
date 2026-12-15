"""Collect the notices shipped with Peek's runtime into OUTPUT/Licenses."""
import argparse
from importlib.metadata import distribution
from pathlib import Path
import re
import shutil
import sys
import sysconfig

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def runtime_packages():
    """Walk runtime dependencies only, independent of other installed tools."""
    pending = [Requirement(line) for line in (HERE / "requirements.txt").read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.startswith("#")]
    seen = set()
    while pending:
        req = pending.pop()
        name = canonicalize_name(req.name)
        if name in seen or (req.marker and not req.marker.evaluate()):
            continue
        seen.add(name)
        package = distribution(name)
        yield package
        # The PyInstaller bootloader ships, its build tools do not.
        if name != "pyinstaller":
            pending.extend(Requirement(dep) for dep in package.requires or ())


def wheel_notices(package, dest):
    """Keep nested native-library licenses as well as each wheel's own license."""
    notices = []
    for entry in sorted(package.files or ()):
        if entry.is_absolute() or ".." in entry.parts:
            continue
        if not ("licenses" in entry.parts or
                re.search(r"(^|_)(licen[cs]e|copying|notice)($|[.-])", entry.name, re.I)):
            continue
        src = Path(entry.locate())
        if src.is_file() and not src.is_symlink():
            notices.append(f"--- {entry.as_posix()} ---\n\n".encode() + src.read_bytes())
    if not notices:
        raise RuntimeError(f"No license found for {package.name} {package.version}")
    (dest / f"{package.name}-{package.version}.txt").write_bytes(b"\n\n".join(notices))


def collect(output):
    dest = output / "Licenses"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "LICENSE", dest / "Peek.txt")
    for base in (Path(sys.base_prefix), Path(sysconfig.get_path("stdlib"))):
        if (base / "LICENSE.txt").is_file():
            shutil.copyfile(base / "LICENSE.txt", dest / f"Python-{sys.version.split()[0]}.txt")
            break
    else:
        raise RuntimeError("No Python LICENSE.txt in the interpreter distribution")
    for package in runtime_packages():
        wheel_notices(package, dest)

    # The versioned files come from the corresponding npm tarballs. The UMD build
    # of polygon-clipping also contains splaytree and robust-predicates.
    server = (ROOT / "peek_server.py").read_text(encoding="utf-8")
    scripts = re.findall(r'https://cdn\.jsdelivr\.net/npm/([\w.-]+)@([\d.]+)/', server)
    if {name for name, _ in scripts} != {"openseadragon", "polygon-clipping"}:
        raise RuntimeError("Check the licenses for the bundled viewer scripts")
    for name, version in scripts + [("splaytree", "3.1.2"), ("robust-predicates", "3.0.2")]:
        shutil.copy(HERE / "licenses" / f"{name}-{version}.txt", dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    collect(parser.parse_args().output)
