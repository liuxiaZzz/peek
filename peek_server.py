#!/usr/bin/env python3
"""Peek Server (v2): browse a folder and zoom into huge images (whole-slide pathology images
included) like in QuPath, with separated read-only reference overlays and auto-saved annotations.

    python3 peek_server.py --path /data/slides --annotations /data/annotations --port 8765

Started for you by the `peek` command (https://github.com/liuxiaZzz/peek). Needs Pillow; openslide-python + openslide-bin
or tifffile + zarr for whole-slide formats (.svs .ndpi .mrxs .scn .ome.tif ...); numpy for GeoJSON overlays.
Listens on 127.0.0.1 only.
"""
import argparse
import base64
import hashlib
import hmac
import html
import http.cookies
import io
import ipaddress
import json
import math
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

# The workspace window needs only the standard library. Load image codecs in the
# viewer process, so opening the app doesn't wait for NumPy and OpenSlide.
FROZEN = getattr(sys, "frozen", False)
NO_CONSOLE = 0x08000000 if os.name == "nt" else 0
Image = ImageDraw = numpy = np = orjson = openslide = tifffile = zarr = None
if not {"--hub", "--share-ctl"}.intersection(sys.argv[1:]):
    try:
        from PIL import Image, ImageDraw
        Image.MAX_IMAGE_PIXELS = None          # large images are the point
    except ImportError:
        Image = ImageDraw = None
    try:
        import numpy
    except Exception:
        numpy = None
    np = numpy
    try:
        import orjson                          # optional: parses big GeoJSON files several times faster
    except Exception:
        orjson = None
    try:
        import openslide
        from openslide.deepzoom import DeepZoomGenerator
    except Exception:                          # missing module or missing C library
        openslide = None
    try:                                       # pyramidal TIFF / OME-TIFF (pyramid in SubIFDs, which
        import numpy                           # OpenSlide does not read)
        import tifffile
        import zarr
        # Import lazily-loaded helpers now, in the main thread. Otherwise the first request thread
        # imports them, and some (fsspec → an unrelated "snappy" package) install signal handlers,
        # which Python only allows in the main thread.
        for _m in ("imagecodecs", "numcodecs", "fsspec", "zarr.storage"):
            try:
                __import__(_m)
            except Exception:
                pass
    except Exception:
        tifffile = zarr = None

WSI_EXT = {".svs", ".ndpi", ".mrxs", ".scn", ".vms", ".vmu", ".bif", ".svslide", ".tif", ".tiff", ".dcm", ".btf", ".tf2", ".tf8"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
TILE, OVERLAP, QUALITY = 254, 2, 82
BRAND = "Peek"
VERSION = "2.2.1"

CLS_DEFAULTS = {
    "tumor": "#e0262b", "tumour": "#e0262b", "npc": "#e0262b",
    "not tumor": "#2f7bff", "not tumour": "#2f7bff",
    "lymphoid": "#ff9d1c", "stroma": "#1fb37a",
    "epithelium": "#18c2e0", "necrosis": "#3c3c46",
}
CLS_PALETTE = ["#e0262b", "#2f7bff", "#1fb37a", "#ff9d1c", "#18c2e0", "#f2d024", "#e84fd0", "#8d6bff", "#9bd13a"]
DEFAULT_CLASSES = [{"name": "Tumor", "color": "#e0262b"}, {"name": "Not tumor", "color": "#2f7bff"}]


def _cls_color(name, idx=0):
    if not name:
        return "#ff3c3c"
    c = CLS_DEFAULTS.get(name.strip().lower())
    return c if c else CLS_PALETTE[idx % len(CLS_PALETTE)]


# ─── image sources ───────────────────────────────────────────────────────────────
MAX_FLAT_TIFF_EDGE = 20_000


class OversizedFlatImage(RuntimeError):
    """A pyramid-aware reader may still succeed, but never decode the entire image."""


def _guard_pillow_tiff(img):
    if img.format == "TIFF" and max(img.size) > MAX_FLAT_TIFF_EDGE:
        raise OversizedFlatImage(f"{img.width}×{img.height} TIFF needs a pyramid-aware reader")


class PilSource:
    """Deep-zoom pyramid for an ordinary image, built lazily level by level."""

    def __init__(self, path):
        with Image.open(path) as img:
            _guard_pillow_tiff(img)
            if img.size[0] * img.size[1] > 500_000_000:          # would need GBs of RAM and minutes
                raise RuntimeError(f"{img.size[0]}×{img.size[1]} is too large for a non-pyramidal image to browse smoothly")
            self.full = img.convert("RGB")
            self.props = {"format": img.format or "image"}
        self.width, self.height = self.full.size
        self.max_level = max(0, math.ceil(math.log2(max(self.width, self.height))))
        self.levels = {self.max_level: self.full}
        self.lock = threading.Lock()

    def level_size(self, level):
        s = 2 ** (self.max_level - level)
        return max(1, math.ceil(self.width / s)), max(1, math.ceil(self.height / s))

    def level_image(self, level):
        with self.lock:
            if level in self.levels:
                return self.levels[level]
            src = min(l for l in self.levels if l > level)
            img = self.levels[src]
            for l in range(src - 1, level - 1, -1):          # halve step by step (better quality)
                img = img.resize(self.level_size(l), Image.BILINEAR)
                if l >= self.max_level - 4:                 # keep the big ones, they are costly
                    self.levels[l] = img
            self.levels[level] = img
            return img

    def tile(self, level, col, row):
        w, h = self.level_size(level)
        x0, y0 = col * TILE - (OVERLAP if col else 0), row * TILE - (OVERLAP if row else 0)
        x1, y1 = min((col + 1) * TILE + OVERLAP, w), min((row + 1) * TILE + OVERLAP, h)
        if x0 >= w or y0 >= h:
            return None
        return self.level_image(level).crop((x0, y0, x1, y1))

    def thumbnail(self, size):
        t = self.full.copy()
        t.thumbnail((size, size))
        return t


class SlideSource:
    """Whole-slide image through OpenSlide's deep-zoom generator."""

    def __init__(self, path):
        self.slide = openslide.OpenSlide(path)
        w, h = self.slide.dimensions
        if self.slide.level_count == 1 and max(w, h) > MAX_FLAT_TIFF_EDGE:
            self.slide.close()
            raise OversizedFlatImage(f"{w}×{h} but OpenSlide sees a single level (no pyramid); zooming would be very slow")
        self.dz = DeepZoomGenerator(self.slide, tile_size=TILE, overlap=OVERLAP, limit_bounds=True)
        self.width, self.height = self.dz.level_dimensions[-1]
        self.max_level = self.dz.level_count - 1
        p = self.slide.properties
        self.props = {k: p.get(v) for k, v in {
            "vendor": openslide.PROPERTY_NAME_VENDOR, "objective": openslide.PROPERTY_NAME_OBJECTIVE_POWER,
            "mpp_x": openslide.PROPERTY_NAME_MPP_X, "mpp_y": openslide.PROPERTY_NAME_MPP_Y}.items() if p.get(v)}
        try:                                       # limit_bounds: (0, 0) here is this point of the slide
            self.offset = (int(p.get("openslide.bounds-x") or 0), int(p.get("openslide.bounds-y") or 0))
        except ValueError:
            self.offset = (0, 0)

    def level_size(self, level):
        return self.dz.level_dimensions[level]

    def tile(self, level, col, row):
        cols, rows = self.dz.level_tiles[level]
        if col >= cols or row >= rows:
            return None
        return self.dz.get_tile(level, (col, row))

    def thumbnail(self, size):
        return self.slide.get_thumbnail((size, size)).convert("RGB")


# Older tifffile/zarr combinations hang when several threads open or read TIFFs at once, so all
# TIFF work goes through one lock. Each read is a few ms; opening a file takes ~1 s once.
TIFF_LOCK = threading.RLock()


class TiffPyramidSource:
    """Pyramidal TIFF / OME-TIFF read with tifffile + zarr: each deep-zoom tile is cut from the
    pyramid level closest to the requested scale, so only a few compressed tiles are decoded."""

    def __init__(self, path):
        with TIFF_LOCK:
            self._init(path)

    def _init(self, path):
        self.lock = TIFF_LOCK
        self.tif = tifffile.TiffFile(path)
        series = self.tif.series[0]
        ome = self.tif.ome_metadata if self.tif.is_ome else None
        if len(series.levels) == 1 and len(self.tif.pages) > 1:
            # Some converters write the pyramid as reduced-resolution pages but describe only the
            # full image in the OME-XML; tifffile then follows the XML and sees one level. Without
            # the OME reading it finds the real pyramid.
            alt = tifffile.TiffFile(path, is_ome=False)
            if len(alt.series[0].levels) > 1:
                self.tif.close()
                self.tif, series = alt, alt.series[0]
            else:
                alt.close()
        self._ome = ome
        axes = series.axes
        if "Y" not in axes or "X" not in axes:
            self.tif.close()
            raise RuntimeError(f"unsupported axes {axes}")
        shape0 = series.levels[0].shape
        height, width = shape0[axes.index("Y")], shape0[axes.index("X")]
        if len(series.levels) == 1 and max(width, height) > MAX_FLAT_TIFF_EDGE:
            self.tif.close()
            raise OversizedFlatImage(f"{width}×{height} single-level TIFF has no pyramid (open a pyramidal OME-TIFF instead)")
        self.axes = axes
        store = series.aszarr()
        z = zarr.open(store, mode="r")
        self.levels = [z[str(i)] for i in range(len(series.levels))] if len(series.levels) > 1 else [z]
        self.height, self.width = height, width
        self.downs = [self.width / lv.shape[axes.index("X")] for lv in series.levels]
        self.max_level = max(0, math.ceil(math.log2(max(self.width, self.height))))
        self.props = {"format": "OME-TIFF" if self._ome else "TIFF",
                      "levels": len(series.levels)}
        if self._ome:
            om = self._ome
            # Pixel area depends on both axes. OME can give each axis its own unit.
            microns = {"pm": 1e-6, "nm": 1e-3, "µm": 1, "μm": 1, "um": 1,
                       "mm": 1e3, "cm": 1e4, "m": 1e6}
            for axis in ("X", "Y"):
                m = re.search(fr'PhysicalSize{axis}="([^"]+)"', om)
                unit = re.search(fr'PhysicalSize{axis}Unit="([^"]+)"', om)
                if not m:
                    continue
                try:
                    v = float(m.group(1))
                except ValueError:
                    continue
                u = unit.group(1) if unit else "µm"
                v *= microns.get(u, 0)
                if math.isfinite(v) and v > 0:
                    self.props["mpp_" + axis.lower()] = f"{v:.6g}"
            mag = re.search(r'NominalMagnification="([^"]+)"', om)
            if mag:
                self.props["objective"] = mag.group(1)

    def _read(self, k, x0, y0, x1, y1):
        """Region [x0,x1)×[y0,y1) of pyramid level k as an RGB PIL image."""
        with self.lock:
            return self._read_unlocked(k, x0, y0, x1, y1)

    def _read_unlocked(self, k, x0, y0, x1, y1):
        idx = []
        for ax in self.axes:
            if ax == "Y": idx.append(slice(y0, y1))
            elif ax == "X": idx.append(slice(x0, x1))
            elif ax in "SC": idx.append(slice(None))
            else: idx.append(0)                      # T, Z, ...: first plane
        a = self.levels[k][tuple(idx)]
        keep = [ax for ax in self.axes if ax in "YXSC"]
        np = numpy
        a = np.asarray(a)
        order = [keep.index("Y"), keep.index("X")] + [i for i, ax in enumerate(keep) if ax in "SC"]
        a = a.transpose(order)
        if a.dtype != np.uint8:                      # e.g. 16-bit: stretch to 8-bit
            hi = float(a.max()) or 1.0
            a = (a.astype(np.float32) * (255.0 / hi)).astype(np.uint8)
        if a.ndim == 2:
            return Image.fromarray(a).convert("RGB")
        ch = a.shape[2]
        if ch == 1:
            return Image.fromarray(a[:, :, 0]).convert("RGB")
        if ch >= 3:
            return Image.fromarray(np.ascontiguousarray(a[:, :, :3]))
        return Image.fromarray(np.ascontiguousarray(a[:, :, 0])).convert("RGB")

    def level_size(self, level):
        s = 2 ** (self.max_level - level)
        return max(1, math.ceil(self.width / s)), max(1, math.ceil(self.height / s))

    def tile(self, level, col, row):
        w, h = self.level_size(level)
        x0, y0 = col * TILE - (OVERLAP if col else 0), row * TILE - (OVERLAP if row else 0)
        x1, y1 = min((col + 1) * TILE + OVERLAP, w), min((row + 1) * TILE + OVERLAP, h)
        if x0 >= w or y0 >= h:
            return None
        ds = 2 ** (self.max_level - level)                       # full-res pixels per tile pixel
        k = max(i for i, d in enumerate(self.downs) if d <= ds * 1.0001) if any(d <= ds * 1.0001 for d in self.downs) else 0
        d = self.downs[k]
        lw = self.levels[k].shape[self.axes.index("X")]
        lh = self.levels[k].shape[self.axes.index("Y")]
        fx0, fy0 = int(x0 * ds / d), int(y0 * ds / d)
        fx1, fy1 = min(lw, math.ceil(x1 * ds / d)), min(lh, math.ceil(y1 * ds / d))
        if fx1 <= fx0 or fy1 <= fy0:
            return None
        img = self._read(k, fx0, fy0, fx1, fy1)
        size = (x1 - x0, y1 - y0)
        return img if img.size == size else img.resize(size, Image.BILINEAR)

    def thumbnail(self, size):
        xi, yi = self.axes.index("X"), self.axes.index("Y")
        # smallest pyramid level that is still at least as big as the thumbnail
        k = len(self.levels) - 1
        while k > 0 and max(self.levels[k].shape[xi], self.levels[k].shape[yi]) < size:
            k -= 1
        lw = self.levels[k].shape[xi]; lh = self.levels[k].shape[yi]
        img = self._read(k, 0, 0, lw, lh)
        img.thumbnail((size, size))
        return img


_pyramid_cache, _pyramid_lock = {}, threading.Lock()


def is_pyramid_tiff(path):
    if not tifffile:
        return False
    with _pyramid_lock:
        if path in _pyramid_cache:
            return _pyramid_cache[path]
    try:
        with TIFF_LOCK, tifffile.TiffFile(path) as t:
            s = t.series[0]
            r = len(s.levels) > 1 or t.is_ome or t.pages[0].is_tiled
    except Exception:
        r = False
    with _pyramid_lock:
        _pyramid_cache[path] = r
    return r


class Sources:
    """Keeps a few recently used images open."""

    def __init__(self, keep=6):
        self.cache, self.keep, self.lock = OrderedDict(), keep, threading.Lock()
        self.opening = {}

    def get(self, path):
        with self.lock:
            if path in self.cache:
                self.cache.move_to_end(path)
                return self.cache[path]
            opening = self.opening.setdefault(path, threading.Lock())
        with opening:                              # first request opens it, others wait for that
            with self.lock:
                if path in self.cache:
                    return self.cache[path]
            src = open_source(path)
        with self.lock:
            self.opening.pop(path, None)
            self.cache[path] = src
            while len(self.cache) > self.keep:
                self.cache.popitem(last=False)
        return src


TIFF_EXT = {".tif", ".tiff", ".btf", ".tf2", ".tf8"}


def open_source(path):
    ext = os.path.splitext(path)[1].lower()
    errors = []
    oversized = None
    if ext in TIFF_EXT and is_pyramid_tiff(path):
        try:
            return TiffPyramidSource(path)
        except OversizedFlatImage as e:
            oversized = e                           # OpenSlide may see levels omitted from OME metadata
        except Exception as e:
            errors.append(f"tifffile: {type(e).__name__}: {e}")
    if openslide and ext in WSI_EXT:
        try:
            return SlideSource(path)
        except OversizedFlatImage as e:
            oversized = oversized or e
        except Exception as e:                       # e.g. a plain (untiled) TIFF
            errors.append(f"openslide: {e}")
    if oversized:
        raise oversized
    if Image and ext in IMG_EXT:
        try:
            return PilSource(path)
        except OversizedFlatImage:
            raise
        except Exception as e:
            errors.append(f"pillow: {e}")
    if ext in WSI_EXT - IMG_EXT and not openslide:
        raise RuntimeError("this slide format needs openslide: pip install --user openslide-python openslide-bin")
    raise RuntimeError("cannot open this file" + (f" ({'; '.join(errors)})" if errors else ""))


def kind(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in WSI_EXT - IMG_EXT or name.lower().endswith((".ome.tif", ".ome.tiff")):
        return "slide"
    return "image" if ext in IMG_EXT else None


# ─── GeoJSON overlays (QuPath exports, CellViT / HoVer-Net / StarDist results …) ──────
# Shapes are drawn here into transparent tiles on the same grid as the image, so even a
# million cells stay smooth in the browser. Coordinates are full-resolution image pixels.
AREA, LINE, POINT = 0, 1, 2                 # what a drawable piece is
HOLE, NUC = 1, 2                            # ring flags: hole of a polygon, nucleus of a cell
GEOM_TYPES = {"Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon", "GeometryCollection"}
QP_IDS = {"PathAnnotationObject": "annotation", "PathDetectionObject": "detection", "PathCellObject": "cell",
          "PathTileObject": "tile", "TMACoreObject": "tma"}       # QuPath 0.2 wrote the type as "id"
DET_TYPES = {"detection", "cell", "tile"}
UNCLASSIFIED = (255, 60, 60)                # QuPath's red for objects without a class
PALETTE = [(255, 159, 210), (134, 171, 255), (255, 200, 87), (103, 232, 176), (186, 140, 255),
           (255, 128, 96), (80, 210, 240), (240, 240, 120), (255, 99, 160), (150, 220, 90)]
GEOJSON_EXT = (".geojson", ".geo.json")
AUTO_LOAD_MAX = 300 << 20                   # matching files bigger than this wait for a click
GRID = 1024.0                               # spatial index cell, in image pixels


def _rgb(v):
    """A QuPath / GeoJSON color: [r, g, b], a packed (A)RGB int, or "#rrggbb"."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (list, tuple)) and len(v) >= 3:
            return tuple(max(0, min(255, int(float(c)))) for c in v[:3])
        if isinstance(v, int):
            return ((v >> 16) & 255, (v >> 8) & 255, v & 255)
        if isinstance(v, str):
            s = v.strip().lstrip("#")
            if len(s) in (6, 8):
                return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except (TypeError, ValueError):
        pass
    return None


def _hex(c):
    return "#%02x%02x%02x" % tuple(int(x) for x in c[:3])


def _auto_color(name, i):
    """Classes without a color: palette colors in order of appearance (no two alike up to 10)."""
    return PALETTE[i % len(PALETTE)] if name else UNCLASSIFIED


def _features(doc):
    """Every Feature in a FeatureCollection, a list of Features (QuPath's other export), a
    single Feature or a bare geometry."""
    if isinstance(doc, list):
        items = doc
    elif isinstance(doc, dict):
        t = doc.get("type")
        if t == "Feature" or (t is None and isinstance(doc.get("geometry"), dict)):
            items = [doc]
        elif t in GEOM_TYPES:
            items = [{"geometry": doc}]
        elif isinstance(doc.get("features"), list):
            items = doc["features"]
        else:
            raise ValueError("this is JSON, but not GeoJSON")
    else:
        raise ValueError("this is JSON, but not GeoJSON")
    for f in items:
        if not isinstance(f, dict):
            continue
        t = f.get("type")
        if t == "FeatureCollection" or isinstance(f.get("features"), list):
            yield from _features(f)
        elif t in GEOM_TYPES:
            yield {"geometry": f}
        elif isinstance(f.get("geometry"), dict):
            yield f


def _units(g):
    """Drawable pieces of a geometry: (kind, [(ring, flag), ...]). Multi-geometries are split,
    so a CellViT-style MultiPolygon holding every cell of a class becomes one piece per cell."""
    if not isinstance(g, dict):
        return
    t, c = g.get("type"), g.get("coordinates")
    if t == "Polygon":
        yield AREA, [(r, HOLE if i else 0) for i, r in enumerate(c or [])]
    elif t == "MultiPolygon":
        for poly in c or []:
            yield AREA, [(r, HOLE if i else 0) for i, r in enumerate(poly or [])]
    elif t == "LineString":
        yield LINE, [(c, 0)]
    elif t == "MultiLineString":
        for line in c or []:
            yield LINE, [(line, 0)]
    elif t == "Point":
        yield POINT, [([c], 0)]
    elif t == "MultiPoint":
        for pt in c or []:
            yield POINT, [([pt], 0)]
    elif t == "GeometryCollection":
        for gg in g.get("geometries") or []:
            yield from _units(gg)


def _describe(f, p):
    """(class name, class color or None, object type) of a feature."""
    c = p.get("classification")
    name, color = "", None
    if isinstance(c, dict):
        nm = c.get("name")
        if not nm and isinstance(c.get("names"), list):         # derived classes: Tumor: Positive
            nm = ": ".join(str(x) for x in c["names"])
        name = str(nm or "")
        color = _rgb(c.get("color", c.get("colorRGB")))
    elif isinstance(c, (str, int)) and not isinstance(c, bool):
        name = str(c)
    else:
        for k in ("class_name", "class", "label", "category", "cell_type", "type"):
            v = p.get(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) != "":
                name = str(v)
                break
    if color is None:
        color = _rgb(p.get("color"))
    ot = str(p.get("objectType") or p.get("object_type") or QP_IDS.get(f.get("id"), "") or "").lower()
    return name, color, ot


MEAS_SKIP = {"classification", "measurements", "objectType", "object_type", "isLocked", "color", "colorRGB", "name"}


def _clean(v):
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)
    if isinstance(v, str) and len(v) > 300:
        return v[:300] + "…"
    return v


def _measurements(p):
    out = []
    m = p.get("measurements")
    if isinstance(m, dict):
        out += [(str(k), v) for k, v in m.items()]
    elif isinstance(m, list):                                      # QuPath 0.2: [{name, value}]
        out += [(str(d.get("name")), d.get("value")) for d in m if isinstance(d, dict)]
    for k, v in p.items():
        if k not in MEAS_SKIP and (v is None or isinstance(v, (str, int, float, bool))):
            out.append((str(k), v))
    return [[k, _clean(v)] for k, v in out[:200] if v is None or isinstance(v, (str, int, float, bool))]


_SCORE_KEYS = ("mean_prob", "mean_probability", "tumor_score", "tumour_score", "score", "prob", "probability", "confidence")
_RANK_KEYS = ("rank_on_slide", "rank")


def _extract_roi_metrics(p):
    """Prefer explicit measurement records over properties. Never infer a unit from bare 'area'."""
    m = p.get("measurements")
    if isinstance(m, list):  # Older QuPath exports use [{name, value}].
        m = {d["name"]: d.get("value") for d in m if isinstance(d, dict) and isinstance(d.get("name"), str)}
    score = area_um2 = rank = None
    for source in (m, p):
        if not isinstance(source, dict):
            continue
        kv = {}
        for k, v in source.items():
            if not isinstance(v, (int, float, str)) or isinstance(v, bool):
                continue
            # Accept Area µm², Area (μm^2), area_um2 etc. Preserve keys in props.
            key = str(k).lower().replace("µ", "u").replace("μ", "u").replace("²", "2").replace("^", "")
            key = re.sub(r"[\s_():\[\]-]+", "_", key).strip("_")
            if key not in _SCORE_KEYS and key not in _RANK_KEYS and key not in ("area_um2", "area_mm2"):
                continue
            try:
                value = float(v)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(value):
                kv[key] = value
        if score is None:
            score = next((kv[k] for k in _SCORE_KEYS if k in kv), None)
        if area_um2 is None:
            area_um2 = kv.get("area_um2")
            if area_um2 is None and "area_mm2" in kv:
                area_um2 = kv["area_mm2"] * 1e6
            if area_um2 is not None and (area_um2 < 0 or not math.isfinite(area_um2)):
                area_um2 = None
        if rank is None:
            rank = next((int(round(kv[k])) for k in _RANK_KEYS if k in kv), None)
    return score, area_um2, rank


def _inside(p, x, y):
    xs, ys = p[:, 0], p[:, 1]
    xj, yj = np.roll(xs, 1), np.roll(ys, 1)
    dy = np.where(yj == ys, 1e-12, yj - ys)
    c = ((ys > y) != (yj > y)) & (x < (xj - xs) * (y - ys) / dy + xs)
    return bool(np.count_nonzero(c) & 1)


def _dist(p, x, y, closed):
    if len(p) == 1:
        return float(math.hypot(p[0, 0] - x, p[0, 1] - y))
    a = p if closed else p[:-1]
    b = np.roll(p, -1, 0) if closed else p[1:]
    ab = b - a
    t = np.clip(((x - a[:, 0]) * ab[:, 0] + (y - a[:, 1]) * ab[:, 1]) / np.maximum((ab * ab).sum(1), 1e-12), 0, 1)
    qx, qy = a[:, 0] + ab[:, 0] * t - x, a[:, 1] + ab[:, 1] * t - y
    return float(np.sqrt(qx * qx + qy * qy).min())


class OverlayData:
    """Shapes of one GeoJSON file in flat numpy arrays plus a grid index:
    xy (P,2) vertices · roff/rflag rings · uoff/ukind/ucls/udet/ufeat pieces · bbox (U,4)."""

    def __init__(self, doc, report=lambda pct: None):
        feats = list(_features(doc))
        nf = len(feats)
        chunks, buf = [], []
        ring_len, ring_flag, unit_nr = [], [], []
        ufeat, ucls, udet, ukind = [], [], [], []
        self.names, self.colors, self.props = [], [], []
        cidx = {}

        def flush():
            if buf:
                chunks.append(np.asarray(buf, dtype=np.float32).reshape(-1, 2))
                buf.clear()

        def ring(r, flag):
            if not isinstance(r, list) or not r:
                return 0
            if len(r[0]) != 2:                                    # x, y, z → x, y
                r = [q[:2] for q in r]
            buf.extend(r)
            ring_len.append(len(r))
            ring_flag.append(flag)
            if len(buf) >= 400_000:
                flush()
            return 1

        for fi, f in enumerate(feats):
            if fi % 5000 == 0:
                report(int(100 * fi / nf))
            p = f.get("properties")
            if not isinstance(p, dict):
                p = {}
            name, color, ot = _describe(f, p)
            ci = cidx.get(name)
            if ci is None:
                ci = cidx[name] = len(self.names)
                self.names.append(name)
                self.colors.append(color or _auto_color(name, sum(1 for n in self.names if n) - 1))
            units = list(_units(f.get("geometry")))
            fidx = len(self.props)
            self.props.append((p, ot))
            det = ot in DET_TYPES or len(units) > 50 or (not ot and nf > 500)
            nuc = list(_units(f.get("nucleusGeometry"))) if len(units) == 1 and f.get("nucleusGeometry") else []
            for kind, rings in units:
                n = sum(ring(r, fl) for r, fl in rings)
                if n and kind == AREA and nuc:
                    n += sum(ring(r, fl | NUC) for _, rr in nuc for r, fl in rr)
                    nuc = []
                if n:
                    unit_nr.append(n); ufeat.append(fidx); ucls.append(ci); udet.append(det); ukind.append(kind)
        flush()
        report(100)
        if not chunks:                               # nothing drawn yet: an empty layer
            chunks = [np.zeros((0, 2), np.float32)]
        self.xy = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
        self.roff = np.zeros(len(ring_len) + 1, np.int64)
        np.cumsum(np.asarray(ring_len, np.int64), out=self.roff[1:])
        self.rflag = np.asarray(ring_flag, np.uint8)
        self.uoff = np.zeros(len(unit_nr) + 1, np.int64)
        np.cumsum(np.asarray(unit_nr, np.int64), out=self.uoff[1:])
        self.ufeat = np.asarray(ufeat, np.int32)
        self.ucls = np.asarray(ucls, np.int32)
        self._class_index = None
        self._class_lock = threading.Lock()
        self.udet = np.asarray(udet, bool)
        self.ukind = np.asarray(ukind, np.uint8)

        x, y, rs, us = self.xy[:, 0], self.xy[:, 1], self.roff[:-1], self.uoff[:-1]
        if not len(us):
            self.bbox, self.extent, self.ncx, self.ncy = np.zeros((0, 4), np.float32), (0.0, 0.0, 0.0, 0.0), 1, 1
            self.s_idx = self.s_key = self.l_idx = np.zeros(0, np.int64)
            self.counts, self.n_det = np.bincount(self.ucls, minlength=len(self.names)), 0
            return
        self.bbox = np.stack([np.minimum.reduceat(np.minimum.reduceat(x, rs), us),
                              np.minimum.reduceat(np.minimum.reduceat(y, rs), us),
                              np.maximum.reduceat(np.maximum.reduceat(x, rs), us),
                              np.maximum.reduceat(np.maximum.reduceat(y, rs), us)], 1)
        b = self.bbox
        self.extent = (float(b[:, 0].min()), float(b[:, 1].min()), float(b[:, 2].max()), float(b[:, 3].max()))
        gx0, gy0 = self.extent[:2]
        self.ncx = int((self.extent[2] - gx0) // GRID) + 1
        self.ncy = int((self.extent[3] - gy0) // GRID) + 1
        small = np.maximum(b[:, 2] - b[:, 0], b[:, 3] - b[:, 1]) <= GRID
        key = ((b[:, 1] - gy0) // GRID).astype(np.int64) * self.ncx + ((b[:, 0] - gx0) // GRID).astype(np.int64)
        si = np.nonzero(small)[0]
        order = np.argsort(key[si], kind="stable")
        self.s_idx, self.s_key = si[order], key[si][order]       # small pieces, by grid cell of their corner
        self.l_idx = np.nonzero(~small)[0]                       # big ones (annotations) are always checked
        self.counts = np.bincount(self.ucls, minlength=len(self.names))
        self.n_det = int(self.udet.sum())

    def query(self, x0, y0, x1, y1):
        """Pieces whose bounding box meets the rectangle."""
        gx0, gy0 = self.extent[:2]
        cx0, cx1 = max(0, int((x0 - GRID - gx0) // GRID)), min(self.ncx - 1, int((x1 - gx0) // GRID))
        cy0, cy1 = max(0, int((y0 - GRID - gy0) // GRID)), min(self.ncy - 1, int((y1 - gy0) // GRID))
        parts = [self.l_idx]
        if cx0 <= cx1 and cy0 <= cy1:
            if (cx1 - cx0 + 1) * (cy1 - cy0 + 1) * 2 >= self.ncx * self.ncy:
                parts.append(self.s_idx)
            else:
                rows = np.arange(cy0, cy1 + 1, dtype=np.int64) * self.ncx
                lo = np.searchsorted(self.s_key, rows + cx0, "left")
                hi = np.searchsorted(self.s_key, rows + cx1, "right")
                parts += [self.s_idx[a:z] for a, z in zip(lo.tolist(), hi.tolist()) if z > a]
        idx = np.concatenate(parts) if len(parts) > 1 else parts[0]
        bb = self.bbox[idx]
        return idx[(bb[:, 0] <= x1) & (bb[:, 2] >= x0) & (bb[:, 1] <= y1) & (bb[:, 3] >= y0)]

    def hit(self, x, y, tol, allow):
        """(piece, distance, box area) of the smallest visible piece at (x, y), or None."""
        idx = self.query(x - tol, y - tol, x + tol, y + tol)
        if len(idx):
            idx = idx[allow(idx)]
        if not len(idx):
            return None
        bb = self.bbox[idx]
        area = (bb[:, 2] - bb[:, 0]) * (bb[:, 3] - bb[:, 1])
        order = np.argsort(area, kind="stable")[:500]
        best = None
        for u, ar in zip(idx[order].tolist(), area[order].tolist()):
            kind = self.ukind[u]
            inside, dist = False, math.inf
            for ri in range(int(self.uoff[u]), int(self.uoff[u + 1])):
                if self.rflag[ri] & NUC:
                    continue
                pts = self.xy[self.roff[ri]:self.roff[ri + 1]].astype(np.float64)
                if kind == AREA and len(pts) >= 3 and _inside(pts, x, y):
                    inside = not inside                          # inside a hole flips it back
                dist = min(dist, _dist(pts, x, y, kind == AREA))
            if inside:                                   # a smaller piece right next to the click wins
                return best or (u, 0.0, ar)
            if dist <= tol and (best is None or dist < best[1]):
                best = (u, dist, ar)
        return best

    def feature_units(self, fi):
        lo = int(np.searchsorted(self.ufeat, fi, "left"))
        return range(lo, int(np.searchsorted(self.ufeat, fi, "right")))

    def class_unit(self, ci, index):
        """Locate a counted piece in source order, even on layers too large to rank."""
        if not (0 <= ci < len(self.counts) and 0 <= index < int(self.counts[ci])):
            return None
        if len(self.names) == 1:
            return index
        # Build on demand. Four bytes per piece, no repeated scans while stepping.
        with self._class_lock:
            if self._class_index is None:
                order = np.argsort(self.ucls, kind="stable").astype(np.int32)
                self._class_index = order, np.cumsum(self.counts) - self.counts
            order, offsets = self._class_index
        return int(order[offsets[ci] + index])

    def _area(self, units):
        """Area of the original polygons in level-zero pixels, before outline simplification."""
        area = 0.0
        for u in units:
            if self.ukind[u] != AREA:
                continue
            for ri in range(int(self.uoff[u]), int(self.uoff[u + 1])):
                if self.rflag[ri] & NUC:
                    continue
                q = self.xy[self.roff[ri]:self.roff[ri + 1]]
                if len(q) < 3:
                    continue
                # Use slices instead of allocating rolled copies of large outlines.
                x, y = q[:, 0], q[:, 1]
                cross = (np.einsum("i,i->", x[:-1], y[1:], dtype=np.float64)
                         - np.einsum("i,i->", x[1:], y[:-1], dtype=np.float64)
                         + float(x[-1]) * float(y[0]) - float(x[0]) * float(y[-1]))
                area += (-0.5 if self.rflag[ri] & HOLE else 0.5) * abs(float(cross))
        return round(area, 1)

    def _metrics(self, p, units, partial=False):
        score, area_um2, rank = _extract_roi_metrics(p)
        # A measurement on a MultiPolygon describes the whole feature, not a selected piece.
        return {"area": self._area(units), "area_um2": None if partial else area_um2,
                "score": score, "rank": rank}

    def annotations(self, shift, limit=5000):
        """One row per annotation (not detection) feature, for the annotation list."""
        sx, sy = shift
        feats = np.unique(self.ufeat[~self.udet])[:limit].tolist()
        rows = []
        for fi in feats:
            us = self.feature_units(fi)
            kinds = {int(self.ukind[u]) for u in us}
            b = self.bbox[us.start:us.stop]
            p, ot = self.props[fi]
            name = p.get("name")
            rows.append({"fi": fi, "cls": self.names[int(self.ucls[us.start])],
                         "name": "" if name in (None, "") else str(name),
                         "kind": "area" if kinds == {AREA} else "line" if kinds == {LINE} else "point" if kinds == {POINT} else "mixed",
                         "area": self._area(us), "parts": len(us),
                         "bbox": [round(float(b[:, 0].min()) - sx, 1), round(float(b[:, 1].min()) - sy, 1),
                                  round(float(b[:, 2].max()) - sx, 1), round(float(b[:, 3].max()) - sy, 1)]})
        return rows

    def geometry(self, fi, shift, unit=None):
        """A feature's shapes in image coordinates: {"polys": [[outer, hole, …], …]} for areas,
        plus "lines" / "points" for the rest."""
        sx, sy = shift
        polys, lines, points = [], [], []
        units = self.feature_units(fi) if unit is None else (unit,)
        for u in units:
            rings = []
            for ri in range(int(self.uoff[u]), int(self.uoff[u + 1])):
                if self.rflag[ri] & NUC:
                    continue
                q = self.xy[self.roff[ri]:self.roff[ri + 1]].astype(np.float64)
                rings.append(np.round(q - (sx, sy), 2).tolist())
            k = self.ukind[u]
            if k == AREA:
                polys.append(rings)
            elif k == LINE:
                lines += rings
            else:
                points += [r[0] for r in rings if r]
        return {"polys": polys, "lines": lines, "points": points}

    def describe(self, u, shift, single=False):
        fi = int(self.ufeat[u])
        p, ot = self.props[fi]
        lo = int(np.searchsorted(self.ufeat, fi, "left"))
        hi = int(np.searchsorted(self.ufeat, fi, "right"))
        units = range(lo, hi)
        if single or hi - lo > 200 or self.roff[self.uoff[hi]] - self.roff[self.uoff[lo]] > 50000:
            units = [u]                                          # one cell of a huge MultiPolygon
        rings = []
        for v in units:
            kd = int(self.ukind[v])
            for ri in range(int(self.uoff[v]), int(self.uoff[v + 1])):
                pts = self.xy[self.roff[ri]:self.roff[ri + 1]]
                if len(pts) > 3000:
                    pts = pts[::math.ceil(len(pts) / 3000)]
                rings.append({"pts": np.round(pts - np.asarray(shift, np.float32), 1).tolist(),
                              "closed": kd == AREA, "point": kd == POINT})
        name = p.get("name")
        partial = len(units) < hi - lo
        return {"class": self.names[int(self.ucls[u])], "fi": fi, "det": bool(self.udet[u]),
                "type": ot or ("detection" if self.udet[u] else "annotation"),
                "name": "" if name in (None, "") else str(name), "props": _measurements(p),
                "parts": hi - lo, "partial": partial, "rings": rings, **self._metrics(p, units, partial)}

    def roi_items(self, shift, vis, cols, st, oid, oname, max_scan=5000):
        """Fast summary of visible features for the read-only ranked ROI list (skips huge cell maps)."""
        if not len(self.ufeat):
            return 0, [], False
        vmask = vis[self.ucls] & np.where(self.udet, st.d, st.a)
        # One MultiPolygon can contain an entire cell map. Bound work by pieces too.
        visible = int(np.count_nonzero(vmask))
        if not visible:
            return 0, [], False
        if visible > max_scan:
            return visible, [], True
        feats = np.unique(self.ufeat[vmask])
        n_vis = int(len(feats))
        sx, sy = shift
        rows = []
        for fi in feats.tolist():
            us = self.feature_units(fi)
            if us.start >= us.stop:
                continue
            u0 = us.start
            c_idx = int(self.ucls[u0])
            kinds = {int(self.ukind[u]) for u in us}
            b = self.bbox[us.start:us.stop]
            p, ot = self.props[fi]
            nm = p.get("name")
            kind = "area" if AREA in kinds else "line" if kinds == {LINE} else "point"
            rows.append({
                "oid": oid,
                "overlay": oname,
                "fi": int(fi),
                "cls": self.names[c_idx],
                "color": _hex(cols[c_idx]),
                "name": "" if nm in (None, "") else str(nm),
                "kind": kind,
                **self._metrics(p, us),
                "bbox": [round(float(b[:, 0].min()) - sx, 1), round(float(b[:, 1].min()) - sy, 1),
                         round(float(b[:, 2].max()) - sx, 1), round(float(b[:, 3].max()) - sy, 1)],
            })
        return n_vis, rows, False


class Overlay:
    def __init__(self, oid, name, size, path=None):
        self.id, self.name, self.size, self.path = oid, name, size, path
        self.state, self.step, self.pct, self.error, self.data = "queued", "", 0, "", None
        self.raw = None

    def info(self):
        d = {"id": self.id, "name": self.name, "size": self.size, "state": self.state, "step": self.step, "pct": self.pct}
        if self.error:
            d["error"] = self.error
        if self.path:
            d["file"] = 1
        if self.data is not None:
            dt = self.data
            d.update(objects=len(dt.ufeat), features=len(dt.props), detections=dt.n_det,
                     annotations=len(dt.ufeat) - dt.n_det,
                     classes=[{"name": n, "color": _hex(c), "count": int(k)}
                              for n, c, k in zip(dt.names, dt.colors, dt.counts.tolist())])
        return d


class Overlays:
    """Loaded GeoJSON files. One loads at a time (big files take GBs while parsing); the
    oldest finished ones are dropped when more than KEEP are around."""
    KEEP = 8

    def __init__(self):
        self.items, self.lock, self.sem = OrderedDict(), threading.Lock(), threading.Semaphore(1)

    def get(self, oid):
        with self.lock:
            o = self.items.get(oid)
            if o:
                self.items.move_to_end(oid)
            return o

    def _add(self, o, reader):
        with self.lock:
            self.items[o.id] = o
            old = [k for k, v in self.items.items() if v.state in ("ready", "error") and k != o.id]
            while len(self.items) > self.KEEP and old:
                self.items.pop(old.pop(0), None)
        threading.Thread(target=self._load, args=(o, reader), daemon=True).start()
        return o

    def from_file(self, path):
        st = os.stat(path)
        oid = "f" + hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:12]
        o = self.get(oid)
        if o and o.state != "error":
            return o

        def reader():
            with open(path, "rb") as fh:
                return fh.read()
        return self._add(Overlay(oid, os.path.basename(path), st.st_size, path), reader)

    def from_bytes(self, data, name):
        o = Overlay("u" + secrets.token_hex(6), name, len(data))
        if len(data) <= 300 << 20:
            o.raw = data                             # edits of a file from the browser go back as a download
        return self._add(o, lambda: data)

    def _load(self, o, reader):
        try:
            if np is None:
                raise RuntimeError("GeoJSON overlays need numpy there: pip install --user numpy")
            with self.sem:
                o.state, o.step = "loading", "read"
                raw = reader()
                o.step = "parse"
                try:
                    doc = orjson.loads(raw) if orjson else json.loads(raw)
                except ValueError as e:
                    raise ValueError(f"not valid JSON ({e})")
                raw = None
                o.step = "index"
                o.data = OverlayData(doc, lambda pct: setattr(o, "pct", pct))
                doc = None
            o.state = "ready"
        except MemoryError:
            o.state, o.error = "error", "not enough memory for this file"
        except (ValueError, RuntimeError, OSError) as e:
            o.state, o.error = "error", str(e)
        except Exception as e:
            o.state, o.error = "error", f"{type(e).__name__}: {e}"


class Style:
    """What the browser wants drawn, sent as base64url JSON in the tile URLs:
    o overlay ids · h hidden classes · c class colors · a/d annotations/detections · fa/fd fill them ·
    fo fill opacity."""

    def __init__(self, s):
        d = {}
        if s:
            try:
                d = json.loads(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8"))
            except Exception:
                d = {}
        if not isinstance(d, dict):
            d = {}
        self.ids = [str(i) for i in (d.get("o") or [])][:16]
        self.hidden = {str(n) for n in (d.get("h") or [])}
        self.colors = {}
        for n, v in (d.get("c") or {}).items():
            c = _rgb(v)
            if c:
                self.colors[str(n)] = c
        self.a, self.d = bool(d.get("a", 1)), bool(d.get("d", 1))
        self.fa, self.fd = bool(d.get("fa", 0)), bool(d.get("fd", 1))
        try:
            self.fo = min(1.0, max(0.0, float(d.get("fo", 0.37))))
        except (TypeError, ValueError):
            self.fo = 0.37


_styles, _styles_lock = OrderedDict(), threading.Lock()


def get_style(s):
    with _styles_lock:
        st = _styles.get(s)
        if st is None:
            st = _styles[s] = Style(s)
            while len(_styles) > 64:
                _styles.popitem(last=False)
        return st


_empty = []


def empty_png():
    if not _empty:
        buf = io.BytesIO()
        Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(buf, "PNG")
        _empty.append(buf.getvalue())
    return _empty[0]


def _stamp(arr, px, py, rgba, q):
    """q×q squares at (px, py): pieces too small to draw as shapes at this zoom."""
    H, W = arr.shape[:2]
    h0 = q // 2
    for dy in range(q):
        yy = py + (dy - h0)
        my = (yy >= 0) & (yy < H)
        for dx in range(q):
            xx = px + (dx - h0)
            m = my & (xx >= 0) & (xx < W)
            if m.any():
                arr[yy[m], xx[m]] = rgba[m]


def _draw_unit(img, draw, d, u, sz, ox, oy, k, S, rgb, ann, st):
    r, g, b = (int(c) for c in rgb)
    kind = d.ukind[u]
    r0, r1 = int(d.uoff[u]), int(d.uoff[u + 1])
    if kind == POINT:
        R = 3 * S
        for ri in range(r0, r1):
            x, y = d.xy[d.roff[ri]].tolist()
            cx, cy = (x - ox) * k, (y - oy) * k
            draw.ellipse((cx - R, cy - R, cx + R, cy + R), fill=(r, g, b, 235), outline=(10, 16, 40, 170), width=S)
        return
    rings = []
    for ri in range(r0, r1):
        a, z = int(d.roff[ri]), int(d.roff[ri + 1])
        pts = d.xy[a:z]
        n = z - a
        if n > 64 and n > 3 * sz:                    # far more vertices than pixels: thin them out
            pts = pts[::max(1, int(n / max(24.0, 3 * sz)))]
        rings.append((((pts - np.float32((ox, oy))) * np.float32(k)).ravel().tolist(), int(d.rflag[ri])))
    fill = kind == AREA and (st.fa if ann else st.fd) and st.fo > 0
    if fill:
        fc = (r, g, b, int(255 * st.fo * (0.75 if ann else 1.0)))
        if any(fl & HOLE for _, fl in rings):
            layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ld = ImageDraw.Draw(layer)
            for P, fl in rings:
                if not fl & NUC and len(P) >= 6:
                    ld.polygon(P, fill=(0, 0, 0, 0) if fl & HOLE else fc)
            img.alpha_composite(layer)
        else:
            for P, fl in rings:
                if not fl & (HOLE | NUC) and len(P) >= 6:
                    draw.polygon(P, fill=fc)
    if not fill or ann or sz >= 8 * S:               # small filled cells: no outline, it would hide the fill
        lw, oc = (2 * S if ann else S), (r, g, b, 255)
        for P, fl in rings:
            if len(P) < 4:
                continue
            draw.line(P + P[:2] if kind == AREA else P, fill=oc, width=lw, joint="curve" if ann else None)


def render_overlay(layers, st, x0, y0, w, h, ds):
    """PNG of the overlays over the tile region (x0, y0, w, h) of a deep-zoom level that has ds
    full-resolution pixels per tile pixel; None when nothing is there."""
    S = 2                                            # draw at 2× and shrink: smooth edges
    k = S / ds
    dots, jobs = [], []
    for d, vis, cols, (sx, sy) in layers:
        ox, oy = x0 * ds + sx, y0 * ds + sy
        pad = 4 * ds
        idx = d.query(ox - pad, oy - pad, ox + w * ds + pad, oy + h * ds + pad)
        if not len(idx):
            continue
        det = d.udet[idx]
        keep = vis[d.ucls[idx]] & np.where(det, st.d, st.a)
        idx, det = idx[keep], det[keep]
        if not len(idx):
            continue
        bb = d.bbox[idx]
        size = np.maximum(bb[:, 2] - bb[:, 0], bb[:, 3] - bb[:, 1]) * k
        kind = d.ukind[idx]
        pts = kind == POINT
        tiny = (~pts & (size < 2 * S)) | (pts & (np.count_nonzero(pts) > 20000))
        if tiny.any():
            tb = bb[tiny]
            px = (((tb[:, 0] + tb[:, 2]) * 0.5 - ox) * k).astype(np.int64)
            py = (((tb[:, 1] + tb[:, 3]) * 0.5 - oy) * k).astype(np.int64)
            q = np.where(pts[tiny] | (size[tiny] >= S), 2 * S, S)
            dots.append((px, py, cols[d.ucls[idx[tiny]]], q))
        rest = ~tiny
        for u, isdet, sz in zip(idx[rest].tolist(), det[rest].tolist(), size[rest].tolist()):
            jobs.append((0 if isdet else 1, d, u, sz, ox, oy, cols))
    if not dots and not jobs:
        return None
    arr = np.zeros((h * S, w * S, 4), np.uint8)
    for px, py, col, q in dots:
        rgba = np.concatenate([col, np.full((len(col), 1), 230, np.uint8)], 1)
        for qq in np.unique(q).tolist():
            m = q == qq
            _stamp(arr, px[m], py[m], rgba[m], qq)
    img = Image.fromarray(arr)
    if jobs:
        draw = ImageDraw.Draw(img)
        jobs.sort(key=lambda j: j[0])                # detections first, annotations on top
        for ann, d, u, sz, ox, oy, cols in jobs:
            _draw_unit(img, draw, d, u, sz, ox, oy, k, S, cols[d.ucls[u]], ann == 1, st)
    img = img.resize((w, h), Image.BOX)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def _stem(name):
    s = os.path.splitext(name.lower())[0]
    return s[:-4] if s.endswith(".ome") else s


def _ov_match(stem, fname):
    """slide.svs ↔ slide.geojson, slide.svs.geojson, slide_cells.geojson, slide-annotations.geojson …"""
    n = fname.lower()
    return n.endswith(GEOJSON_EXT) and len(n) > len(stem) and n.startswith(stem) and n[len(stem)] in "._- "


# ─── web server ──────────────────────────────────────────────────────────────────
def _rel(path, root):                                # URLs use "/" even on Windows
    return os.path.relpath(path, root).replace(os.sep, "/")


def _outline_stem(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    return stem[:-4] if stem.lower().endswith(".ome") else stem


def _file_ver(path):
    try:
        st = os.stat(path)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


FORBIDDEN_AN_DIRS = {"/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr"}


def _is_forbidden_dir(p):
    if p in FORBIDDEN_AN_DIRS or os.path.splitdrive(p)[1] in ("\\", "/") or re.match(r"^[a-zA-Z]:[\\/]*$", p):
        return True
    low = p.replace("/", "\\").lower().rstrip("\\")
    return low in ("c:\\windows", "c:\\windows\\system32", "c:\\program files", "c:\\program files (x86)")


def _nested_geojson(sub):
    """Share the same depth limit between folder badges and automatic overlay loading."""
    if os.path.islink(sub):
        return
    for top, subdirs, files in os.walk(sub):
        subdirs[:] = [s for s in subdirs if not s.startswith(".")]
        if top[len(sub):].count(os.sep) >= 2:
            subdirs[:] = []
        for name in sorted(files):
            if name.lower().endswith(GEOJSON_EXT):
                yield os.path.join(top, name)


class App:
    def __init__(self, path, locked=False):
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.isdir(path):
            self.root, self.start = path, ""
        else:
            self.root, self.start = os.path.dirname(path), os.path.basename(path)
        self.root = os.path.realpath(self.root)      # resolve() and _rel() must use the same root
        self.locked = bool(locked)
        self.public_root = os.path.basename(self.root) or "Slides"
        self.public_outline = ""
        self.sources = Sources()
        self.thumbs, self.thumb_lock = OrderedDict(), threading.Lock()
        self.host = platform.node().split(".")[0]
        self.overlays = Overlays()
        self.cli_overlays = []                       # --overlay files: shown on the start image(s)
        self.shifts = {}
        self.otiles, self.otile_lock = OrderedDict(), threading.Lock()
        self.outline_dir = None                      # -a / --annotations / --outlines
        self.project_classes = [dict(c) for c in DEFAULT_CLASSES]
        self.an_lock = threading.Lock()
        self.backed_up = set()

    def class_hex(self, name):
        if not name:
            return "#ff3c3c"
        low = name.strip().lower()
        for c in self.project_classes:
            if c["name"].lower() == low:
                return c["color"]
        return _cls_color(name, len(self.project_classes))

    def _project_file(self):
        return os.path.join(self.outline_dir, ".peek", "project.json") if self.outline_dir else None

    def _save_project_unlocked(self):
        if not self.outline_dir:
            return
        try:
            peek_dir = os.path.join(self.outline_dir, ".peek")
            os.makedirs(peek_dir, exist_ok=True)
            pf = os.path.join(peek_dir, "project.json")
            tmp = os.path.join(peek_dir, f".project.{secrets.token_hex(4)}.tmp")
            payload = {"version": 2, "classes": self.project_classes, "updated": int(time.time())}
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, pf)
        except OSError:
            pass

    def _discover_classes(self, folder):
        if not os.path.isdir(folder):
            return []
        found, seen = [], set()
        try:
            names = sorted(n for n in os.listdir(folder) if n.lower().endswith(GEOJSON_EXT) and not n.startswith("."))
        except OSError:
            return []
        for n in names[:20]:
            fp = os.path.join(folder, n)
            try:
                if not os.path.isfile(fp) or os.path.getsize(fp) > (5 << 20):
                    continue
                with open(fp, "rb") as fh:
                    raw = fh.read()
                doc = orjson.loads(raw) if orjson else json.loads(raw)
                for f in _features(doc):
                    p = f.get("properties")
                    if not isinstance(p, dict):
                        continue
                    cn, rgb, _ = _describe(f, p)
                    cn = cn.strip()
                    if cn and cn.lower() not in seen:
                        seen.add(cn.lower())
                        found.append({"name": cn, "color": _hex(rgb) if rgb else _cls_color(cn, len(found))})
                        if len(found) >= 30:
                            return found
            except Exception:
                continue
        return found

    def set_outline_dir(self, path, cli_classes=None):
        od = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
        if _is_forbidden_dir(od):
            raise PermissionError(f"cannot use system directory for annotations: {od}")
        if os.path.exists(od) and not os.path.isdir(od):
            raise RuntimeError(f"annotation path is not a folder: {od}")
        with self.an_lock:
            self.outline_dir = od
            self.public_outline = os.path.basename(od) or "annotations"
            saved = []
            pf = self._project_file()
            if pf and os.path.isfile(pf):
                try:
                    with open(pf, "r", encoding="utf-8") as fh:
                        meta = json.load(fh)
                    for i, c in enumerate(meta.get("classes") or []):
                        if isinstance(c, dict) and str(c.get("name") or "").strip():
                            nm = str(c["name"]).strip()
                            rgb = _rgb(c.get("color"))
                            saved.append({"name": nm, "color": _hex(rgb) if rgb else _cls_color(nm, i)})
                        elif isinstance(c, str) and c.strip():
                            nm = c.strip()
                            saved.append({"name": nm, "color": _cls_color(nm, i)})
                except Exception:
                    saved = []
            if cli_classes:
                smap = {c["name"].lower(): c["color"] for c in saved}
                self.project_classes = [{"name": n, "color": smap.get(n.lower()) or _cls_color(n, i)}
                                        for i, n in enumerate(cli_classes[:30])]
                self._save_project_unlocked()
            elif saved:
                self.project_classes = saved[:30]
            else:
                disc = self._discover_classes(od)
                if disc:
                    self.project_classes = disc[:30]
                    self._save_project_unlocked()
                elif os.path.isdir(od):
                    self._save_project_unlocked()

    def resolve(self, rel):
        full = os.path.realpath(os.path.join(self.root, rel or ""))
        root = os.path.realpath(self.root)
        if full != root and not full.startswith(os.path.join(root, "")):   # "C:\\" ends with a separator already
            raise PermissionError("outside the folder being viewed")
        return full

    def listing(self, rel, with_json=False):
        full = self.resolve(rel)
        open_name = ""
        if os.path.isfile(full):                     # a link to an image: list its folder, open it
            full, open_name = os.path.dirname(full), os.path.basename(full)
        dirs, files, geo = [], [], []
        with os.scandir(full) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir():
                        dirs.append({"name": e.name, "type": "dir"})
                    elif e.name.lower().endswith((".geojson", ".json")):
                        if e.name.lower().endswith(GEOJSON_EXT):
                            geo.append(e.name)
                        if with_json:
                            files.append({"name": e.name, "type": "geojson", "size": e.stat().st_size})
                    else:
                        k = kind(e.name)
                        if k:
                            files.append({"name": e.name, "type": k, "size": e.stat().st_size})
                except OSError:
                    pass
        by_name = {d["name"].lower(): d["name"] for d in dirs}
        for f in files:
            if f["type"] == "geojson":
                continue
            full_img = os.path.join(full, f["name"])
            op = None
            if self.outline_dir:
                try:
                    op = self.outline_path(full_img)
                    if os.path.isfile(op) and os.path.getsize(op) > 2:
                        f["ol"] = 1
                except (PermissionError, OSError):
                    op = None
            if geo or by_name:                       # read-only reference GeoJSONs next to the image
                stem = _stem(f["name"])
                op_real = os.path.realpath(op) if op else None
                f["ov"] = sum(1 for g in geo if _ov_match(stem, g)
                              and (not op_real or os.path.realpath(os.path.join(full, g)) != op_real))
                sub = by_name.get(stem)
                if not f["ov"] and sub and not with_json:
                    candidates = _nested_geojson(os.path.join(full, sub))
                    if any(not op_real or os.path.realpath(path) != op_real for path in candidates):
                        f["ov"] = 1
        key = lambda d: d["name"].lower()
        return {"path": _rel(full, self.root) if full != os.path.realpath(self.root) else "",
                "root": self.public_root if self.locked else self.root, "host": self.host,
                "open": open_name, "entries": sorted(dirs, key=key) + sorted(files, key=key)}

    def thumb(self, rel, size=320):
        key = (rel, size)
        with self.thumb_lock:
            if key in self.thumbs:
                return self.thumbs[key]
        full = self.resolve(rel)
        ext = os.path.splitext(full)[1].lower()
        img = None
        if (ext in TIFF_EXT and is_pyramid_tiff(full)) or (openslide and ext in WSI_EXT):
            try:
                img = self.sources.get(full).thumbnail(size)
            except OversizedFlatImage:
                raise
            except Exception:
                img = None
        if img is None:
            with Image.open(full) as im:
                _guard_pillow_tiff(im)
                im.draft("RGB", (size, size))               # fast path for JPEG
                img = im.convert("RGB")
                img.thumbnail((size, size))
        data = jpeg(img, 80)
        with self.thumb_lock:
            self.thumbs[key] = data
            while len(self.thumbs) > 400:
                self.thumbs.popitem(last=False)
        return data

    def info(self, rel):
        src = self.sources.get(self.resolve(rel))
        return {"width": src.width, "height": src.height, "tileSize": TILE, "overlap": OVERLAP,
                "maxLevel": src.max_level, "props": src.props}

    # ── overlays (read-only reference layers) & working annotations ──
    def outline_path(self, full):
        """With -a / --annotations: the image's working annotation file <stem>.geojson.
        The filename comes strictly from the image, never from the browser."""
        path = os.path.join(self.outline_dir, _outline_stem(full) + ".geojson")
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
            raise PermissionError("the annotation file name is taken by a link or a folder")
        return path

    def ov_candidates(self, full):
        """Read-only reference GeoJSON files matching an image: sidecars named like it next to it,
        or anything in a subfolder named like it (CellViT: <slide>/cell_detection/cells.geojson).
        Working annotations in self.outline_dir are excluded here and served via /api/an/*."""
        d, stem = os.path.dirname(full), _stem(os.path.basename(full))
        op_real = None
        if self.outline_dir:
            try:
                op_real = os.path.realpath(self.outline_path(full))
            except PermissionError:
                op_real = None
        out = []
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return out
        out += [os.path.join(d, n) for n in names if _ov_match(stem, n)]
        for n in names:
            sub = os.path.join(d, n)
            if n.lower() == stem and os.path.isdir(sub):
                for path in _nested_geojson(sub):
                    out.append(path)
                    if len(out) > 24:
                        break
        if op_real:
            out = [p for p in out if os.path.realpath(p) != op_real]
        return out[:24]

    def ov_auto(self, rel):
        full = self.resolve(rel)
        out, seen = [], set()
        cli = self.cli_overlays if (not self.start or rel == self.start) else []
        for path in cli + self.ov_candidates(full):
            if path in seen:
                continue
            seen.add(path)
            try:
                size = os.path.getsize(path)
                if path in cli or size <= AUTO_LOAD_MAX:
                    info = self.overlays.from_file(path).info()
                else:
                    info = {"id": None, "name": os.path.basename(path), "size": size, "state": "available",
                            "file": _rel(path, self.root)}
            except OSError as e:
                info = {"id": None, "name": os.path.basename(path), "state": "error", "error": str(e)}
            info["auto"] = 1
            out.append(info)
        return out

    def ov_load(self, rel):
        full = self.resolve(rel)
        if not os.path.isfile(full):
            raise RuntimeError("not a file")
        return self.overlays.from_file(full).info()

    def ov_shift(self, src, o):
        """Slides read with limit_bounds start at the scanned area; coordinates written for the
        whole slide (not QuPath) then need moving. Decided by which frame the shapes fit in."""
        key = (id(src), src.width, src.height, o.id)
        s = self.shifts.get(key)
        if s is None:
            s = (0.0, 0.0)
            bx, by = getattr(src, "offset", (0, 0))
            if bx or by:
                x0, y0, x1, y1 = o.data.extent
                W, H = src.width, src.height
                fits = lambda sx, sy: (x0 - sx > -0.02 * W and y0 - sy > -0.02 * H and
                                       x1 - sx < 1.02 * W and y1 - sy < 1.02 * H)
                if not fits(0, 0) and fits(bx, by):
                    s = (float(bx), float(by))
            self.shifts[key] = s
        return s

    def ov_layers(self, rel, st):
        src = self.sources.get(self.resolve(rel))
        out = []
        for oid in st.ids:
            o = self.overlays.get(oid)
            if not o or o.state != "ready":
                continue
            d = o.data
            vis = np.array([n not in st.hidden for n in d.names], bool)
            cols = np.array([st.colors.get(n) or c for n, c in zip(d.names, d.colors)], np.uint8).reshape(-1, 3)
            out.append((o, d, vis, cols, self.ov_shift(src, o)))
        return src, out

    def ov_tile(self, rel, s, level, col, row):
        key = (rel, s, level, col, row)
        with self.otile_lock:
            if key in self.otiles:
                self.otiles.move_to_end(key)
                return self.otiles[key]
        st = get_style(s)
        src, layers = self.ov_layers(rel, st)
        png = None
        if layers:
            w, h = src.level_size(level)
            x0, y0 = col * TILE - (OVERLAP if col else 0), row * TILE - (OVERLAP if row else 0)
            x1, y1 = min((col + 1) * TILE + OVERLAP, w), min((row + 1) * TILE + OVERLAP, h)
            if x0 < w and y0 < h:
                png = render_overlay([l[1:] for l in layers], st, x0, y0, x1 - x0, y1 - y0,
                                     2 ** (src.max_level - level))
        png = png or empty_png()
        with self.otile_lock:
            self.otiles[key] = png
            while len(self.otiles) > 1500:
                self.otiles.popitem(last=False)
        return png

    def ov_hit(self, rel, s, x, y, tol):
        st = get_style(s)
        src, layers = self.ov_layers(rel, st)
        best = None
        for o, d, vis, cols, shift in reversed(layers):          # the top overlay first
            allow = lambda idx, d=d, vis=vis: vis[d.ucls[idx]] & np.where(d.udet[idx], st.d, st.a)
            r = d.hit(x + shift[0], y + shift[1], tol, allow)
            if r and (best is None or (r[1], r[2]) < (best[0][1], best[0][2])):
                best = (r, o, d, cols, shift)
        if not best:
            return {}
        (u, _, _), o, d, cols, shift = best
        out = d.describe(u, shift)
        out.update(overlay=o.name, oid=o.id, color=_hex(cols[d.ucls[u]]))
        return out

    def ov_items(self, rel, s, limit=500):
        st = get_style(s)
        src, layers = self.ov_layers(rel, st)
        limit = max(1, min(2000, int(limit)))
        total_vis, too_many = 0, False
        rows = []
        for o, d, vis, cols, shift in layers:
            n_vis, part, over = d.roi_items(shift, vis, cols, st, o.id, o.name)
            total_vis += n_vis
            if over:
                too_many = True
            else:
                rows.extend(part)
        if too_many:
            return {"total": total_vis, "too_many": True, "capped": True, "has_score": False, "items": []}
        # Exclude unscored reference guide lines (e.g. pen circles) when area/point ROIs exist
        area_or_scored = [r for r in rows if r["kind"] != "line" or r["score"] is not None]
        if area_or_scored:
            total_vis -= (len(rows) - len(area_or_scored))
            rows = area_or_scored
        has_score = any(r["score"] is not None for r in rows)
        rows.sort(key=lambda r: (
            r["score"] is None,
            -(r["score"] if r["score"] is not None else 0.0),
            -(r["area_um2"] if r["area_um2"] is not None else r["area"]),
            r["cls"],
            r["fi"],
        ))
        return {"total": len(rows), "too_many": False, "capped": len(rows) > limit,
                "has_score": has_score, "items": rows[:limit]}

    def ov_item(self, rel, s, oid, fi=None, copy_geom=False, *, ci=None, index=0):
        """Ranked rows address a feature. Class rows address one of its drawable pieces."""
        src = self.sources.get(self.resolve(rel))
        o = self.overlays.get(oid)
        if not o or o.state != "ready" or o.data is None:
            return {}
        d, shift = o.data, self.ov_shift(src, o)
        if ci is not None:
            u = d.class_unit(ci, index)
            if u is None:
                return {}
            fi = int(d.ufeat[u])
        else:
            if fi is None or not 0 <= fi < len(d.props):
                return {}
            us = d.feature_units(fi)
            if not us:
                return {}
            u = us.start
        out = d.describe(u, shift, single=ci is not None)
        color = get_style(s).colors.get(out["class"], d.colors[d.ucls[u]])
        out.update(overlay=o.name, oid=o.id, color=_hex(color))
        if ci is not None:
            bbox = [round(float(v) - delta, 1) for v, delta in zip(d.bbox[u], shift * 2)]
            out.update(ci=ci, index=index, count=int(d.counts[ci]), bbox=bbox)
        if copy_geom:
            out["polys"] = d.geometry(fi, shift, unit=u if ci is not None else None)["polys"]
            # The detail view lists measurements before other scalar properties.
            # Keep the boundary so e.g. a top-level probability cannot replace a measured score on copy.
            out["measurement_count"] = len(_measurements({"measurements": d.props[fi][0].get("measurements")}))
        return out

    # ── working annotation layer (/api/an/*) ──
    @staticmethod
    def _clean_polys(raw_polys, sx=0.0, sy=0.0, sign=1.0):
        out = []
        for poly in raw_polys or []:
            if not isinstance(poly, list):
                continue
            rings = []
            for ring in poly:
                if not isinstance(ring, list):
                    continue
                pts = [[round(float(pt[0]) + sign * sx, 2), round(float(pt[1]) + sign * sy, 2)]
                       for pt in ring if isinstance(pt, (list, tuple)) and len(pt) >= 2]
                if len(pts) >= 3:
                    if pts[0] != pts[-1]:
                        pts.append(list(pts[0]))
                    if len(pts) >= 4:
                        rings.append(pts)
            if rings:
                out.append(rings)
        return out

    def an_get(self, rel):
        full = self.resolve(rel)
        fname = _outline_stem(full) + ".geojson"
        if not self.outline_dir:
            return {"dir": "", "file": fname, "exists": False, "ver": "", "shift": [0.0, 0.0],
                    "classes": self.project_classes, "items": []}
        path = self.outline_path(full)
        shown_dir = self.public_outline if self.locked else self.outline_dir
        with self.an_lock:
            if not os.path.isfile(path):
                return {"dir": shown_dir, "file": os.path.basename(path), "exists": False, "ver": "",
                        "shift": [0.0, 0.0], "classes": self.project_classes, "items": []}
            ver = _file_ver(path)
            with open(path, "rb") as fh:
                raw = fh.read()
        doc = orjson.loads(raw) if orjson else json.loads(raw)
        feats = list(_features(doc))
        sx, sy = 0.0, 0.0
        try:
            src = self.sources.get(full)
            bx, by = getattr(src, "offset", (0, 0))
            if (bx or by) and feats:
                xs, ys = [], []
                for f in feats:
                    g = f.get("geometry") or {}
                    gt, gc = g.get("type"), g.get("coordinates") or []
                    polys = [gc] if gt == "Polygon" else gc if gt == "MultiPolygon" else []
                    for poly in polys:
                        for ring in (poly or [])[:1]:
                            for pt in ring or []:
                                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                                    xs.append(float(pt[0]))
                                    ys.append(float(pt[1]))
                if xs:
                    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
                    W, H = src.width, src.height
                    fits = lambda ox, oy: (x0 - ox > -0.02 * W and y0 - oy > -0.02 * H and
                                           x1 - ox < 1.02 * W and y1 - oy < 1.02 * H)
                    if not fits(0, 0) and fits(bx, by):
                        sx, sy = float(bx), float(by)
        except Exception:
            pass
        items = []
        known = {c["name"].lower() for c in self.project_classes}
        added_cls = False
        for f in feats:
            g = f.get("geometry")
            if not isinstance(g, dict):
                continue
            gt = g.get("type")
            if gt == "Polygon":
                raw_polys = [g.get("coordinates") or []]
            elif gt == "MultiPolygon":
                raw_polys = g.get("coordinates") or []
            else:
                continue
            polys = self._clean_polys(raw_polys, sx, sy, sign=-1.0)
            if not polys:
                continue
            p = f.get("properties")
            if not isinstance(p, dict):
                p = {}
            cls_name, rgb, _ = _describe(f, p)
            cls_name = cls_name.strip()
            if cls_name and cls_name.lower() not in known and len(self.project_classes) < 30:
                col = _hex(rgb) if rgb else _cls_color(cls_name, len(self.project_classes))
                self.project_classes.append({"name": cls_name, "color": col})
                known.add(cls_name.lower())
                added_cls = True
            color = _hex(rgb) if rgb else self.class_hex(cls_name)
            extra = {k: v for k, v in p.items()
                     if k not in ("classification", "objectType", "object_type", "color", "colorRGB", "name")}
            nm = p.get("name")
            it = {"id": str(f.get("id") or uuid.uuid4()), "cls": cls_name, "color": color,
                  "name": "" if nm in (None, "") else str(nm), "polys": polys}
            if extra:
                it["extra"] = extra
            items.append(it)
        if added_cls:
            with self.an_lock:
                self._save_project_unlocked()
        return {"dir": shown_dir, "file": os.path.basename(path), "exists": True, "ver": ver,
                "shift": [sx, sy], "classes": self.project_classes, "items": items}

    def an_save(self, req):
        if not self.outline_dir:
            if self.locked:
                raise PermissionError("annotations are disabled in this view-only share")
            raise RuntimeError("no annotation folder configured")
        rel = req.get("p") or ""
        full = self.resolve(rel)
        path = self.outline_path(full)
        sh = req.get("shift") or [0.0, 0.0]
        sx, sy = (float(sh[0]), float(sh[1])) if len(sh) >= 2 else (0.0, 0.0)
        force = bool(req.get("force"))
        req_ver = req.get("ver")
        with self.an_lock:
            exists = os.path.isfile(path)
            cur_ver = _file_ver(path) if exists else ""
            if not force and req_ver is not None and str(req_ver) != cur_ver:
                return {"ok": False, "conflict": True, "ver": cur_ver, "error": "file changed on disk"}
            kept_other = []
            if exists:
                try:
                    with open(path, "rb") as fh:
                        old_doc = orjson.loads(fh.read()) if orjson else json.loads(fh.read())
                    for f in _features(old_doc):
                        gt = (f.get("geometry") or {}).get("type")
                        if gt not in ("Polygon", "MultiPolygon"):
                            kept_other.append(f if "type" in f else {"type": "Feature", "properties": {}, **f})
                except Exception:
                    kept_other = []
                if path not in self.backed_up:
                    bak_dir = os.path.join(self.outline_dir, ".peek", "backups")
                    os.makedirs(bak_dir, exist_ok=True)
                    shutil.copy2(path, os.path.join(bak_dir, os.path.basename(path) + ".bak"))
                    self.backed_up.add(path)
            else:
                self.backed_up.add(path)
            out_feats = []
            for it in req.get("items") or []:
                if not isinstance(it, dict):
                    continue
                polys = self._clean_polys(it.get("polys") or [], sx, sy, sign=1.0)
                if not polys:
                    continue
                geom = {"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1 else {"type": "MultiPolygon", "coordinates": polys}
                props = dict(it.get("extra") or {}) if isinstance(it.get("extra"), dict) else {}
                props["objectType"] = "annotation"
                nm = str(it.get("name") or "").strip()
                if nm:
                    props["name"] = nm
                else:
                    props.pop("name", None)
                cls_name = str(it.get("cls") or "").strip()
                if cls_name:
                    c = _rgb(it.get("color")) or _rgb(self.class_hex(cls_name)) or (224, 38, 43)
                    props["classification"] = {"name": cls_name, "color": [int(c[0]), int(c[1]), int(c[2])]}
                else:
                    props.pop("classification", None)
                out_feats.append({"type": "Feature", "id": str(it.get("id") or uuid.uuid4()),
                                  "geometry": geom, "properties": props})
            all_feats = kept_other + out_feats
            if not all_feats:
                if exists:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                return {"ok": True, "file": os.path.basename(path), "exists": False, "ver": "", "count": 0}
            os.makedirs(self.outline_dir, exist_ok=True)
            peek_dir = os.path.join(self.outline_dir, ".peek")
            os.makedirs(peek_dir, exist_ok=True)
            doc_out = {"type": "FeatureCollection", "features": all_feats}
            data = orjson.dumps(doc_out) if orjson else json.dumps(doc_out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            tmp = os.path.join(peek_dir, f".{os.path.basename(path)}.{secrets.token_hex(4)}.tmp")
            with open(tmp, "wb") as fh:
                fh.write(data)
            if exists:
                shutil.copymode(path, tmp)
            os.replace(tmp, path)
            if not os.path.isfile(os.path.join(peek_dir, "project.json")):
                self._save_project_unlocked()
            return {"ok": True, "file": os.path.basename(path), "exists": True, "ver": _file_ver(path), "count": len(out_feats)}

    def an_project(self, req):
        if self.locked and not self.outline_dir:
            raise PermissionError("annotations are disabled in this view-only share")
        raw_cls = req.get("classes") or []
        norm, seen = [], set()
        for i, c in enumerate(raw_cls):
            nm = str(c.get("name") if isinstance(c, dict) else c or "").strip()
            if not nm or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            rgb = _rgb(c.get("color")) if isinstance(c, dict) else None
            norm.append({"name": nm, "color": _hex(rgb) if rgb else self.class_hex(nm)})
            if len(norm) >= 30:
                break
        if norm:
            with self.an_lock:
                if self.locked:
                    by_low = {c["name"].lower(): c for c in norm}
                    merged, seen_m = [], set()
                    for cur in self.project_classes:
                        k = cur["name"].lower()
                        seen_m.add(k)
                        merged.append(by_low.get(k, cur))
                    for c in norm:
                        if c["name"].lower() not in seen_m and len(merged) < 30:
                            seen_m.add(c["name"].lower())
                            merged.append(c)
                    norm = merged
                self.project_classes = norm
                self._save_project_unlocked()
        return {"ok": True, "classes": self.project_classes}

    def an_dirs(self, p=""):
        if self.locked:
            raise PermissionError("annotation folder is locked in shared mode")
        base = p.strip() if p else (self.outline_dir or os.path.dirname(self.root) or self.root)
        full = os.path.abspath(os.path.expanduser(base))
        if not p and not os.path.isdir(full):
            full = os.path.dirname(self.root) if os.path.isdir(os.path.dirname(self.root)) else self.root
        dirs = []
        geo_here = 0
        try:
            with os.scandir(full) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    try:
                        if e.is_dir():
                            sub = e.path
                            has_peek = os.path.isfile(os.path.join(sub, ".peek", "project.json"))
                            n_geo = 0
                            try:
                                with os.scandir(sub) as sit:
                                    for se in sit:
                                        if not se.name.startswith(".") and se.name.lower().endswith(GEOJSON_EXT):
                                            n_geo += 1
                            except OSError:
                                pass
                            dirs.append({"name": e.name, "path": sub, "peek": has_peek, "geojson": n_geo})
                        elif e.name.lower().endswith(GEOJSON_EXT):
                            geo_here += 1
                    except OSError:
                        pass
        except OSError as e:
            return {"error": str(e)}
        dirs.sort(key=lambda d: (not d["peek"], -d["geojson"], d["name"].lower()))
        parent = os.path.dirname(full)
        sugs = []
        for label, sp in [("../annotations", os.path.join(os.path.dirname(self.root), "annotations")),
                          ("./annotations", os.path.join(self.root, "annotations"))]:
            sp = os.path.abspath(sp)
            if not _is_forbidden_dir(sp) and all(x["path"] != sp for x in sugs):
                sugs.append({"label": label, "path": sp, "exists": os.path.isdir(sp)})
        return {"path": full, "parent": parent if parent != full else "", "geojson": geo_here,
                "peek": os.path.isfile(os.path.join(full, ".peek", "project.json")),
                "dirs": dirs, "suggestions": sugs}

    def an_set_dir(self, req):
        if self.locked:
            raise PermissionError("annotation folder is locked in shared mode")
        raw = str(req.get("dir") or "").strip()
        if not raw:
            raise RuntimeError("empty folder path")
        d = os.path.expanduser(raw)
        if not os.path.isabs(d):
            d = os.path.join(self.root, d)
        d = os.path.abspath(d)
        if _is_forbidden_dir(d):
            raise PermissionError(f"cannot use system directory: {d}")
        if req.get("mkdir"):
            os.makedirs(d, exist_ok=True)
        elif not os.path.isdir(d):
            raise RuntimeError(f"no such folder: {d}")
        self.set_outline_dir(d)
        return {"ok": True, "dir": self.outline_dir, "classes": self.project_classes}


def jpeg(img, q=QUALITY):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    return buf.getvalue()


IDLE_LIMIT = 3 * 3600          # exit after 3 h without requests, in case nobody stops us
last_request = [0.0]


def watchdog():
    import time
    last_request[0] = time.time()
    while True:
        time.sleep(60)
        if time.time() - last_request[0] > IDLE_LIMIT:
            os._exit(0)


def _watch_parent(on_exit):
    """The owner holds the write end for its entire lifetime, even during sleep."""
    def monitor():
        try:
            while os.read(0, 4096):
                pass
        finally:
            on_exit()

    threading.Thread(target=monitor, daemon=True).start()


def _share_denied_html(zh=True, rate_limited=False):
    if rate_limited:
        title = "请求过于频繁" if zh else "Too many attempts"
        msg = "请在 1 分钟后重试。" if zh else "Try again in one minute."
    elif zh:
        title = "需要共享链接"
        msg = "请打开完整链接，或向共享者索取新链接。"
    else:
        title = "Share link required"
        msg = "Open the full link or ask the owner for a new one."
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Peek · {html.escape(title)}</title>"
        "<style>:root{color-scheme:light dark;--bg:#f6f6f7;--card:#fff;--fg:#1c1c1e;--mute:#6e6e73;--line:#e5e5ea}"
        "@media(prefers-color-scheme:dark){:root{--bg:#161618;--card:#222225;--fg:#f5f5f7;--mute:#a1a1a6;--line:#38383d}}"
        "body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:var(--bg);color:var(--fg);"
        "font:14px/1.6 system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',sans-serif}"
        ".box{max-width:440px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:28px;box-shadow:0 10px 30px #0002}"
        "h1{margin:0 0 10px;font-size:18px}p{margin:0;color:var(--mute);font-size:13.5px}</style></head>"
        f"<body><div class='box'><h1>🔒 {html.escape(title)}</h1><p>{html.escape(msg)}</p></div></body></html>"
    )


def make_handler(app, share_token="", share_id="", stop_cb=None):
    import copy
    import time
    fail_lock = threading.Lock()
    fail_ips = {}
    # Side-by-side windows share decoded slides, SSH and the write lock. Only
    # detach the annotation destination when a window selects another folder.
    view_apps = {}
    view_lock = threading.Lock()

    def select_view(request, url, query):
        wid = request.headers.get("X-Peek-View") or query.get("w", "")
        if share_token or app.locked or not re.fullmatch(r"[a-f0-9]{32}", wid):
            return "", app
        with view_lock:
            if url.path == "/" and request.command == "GET" and wid not in view_apps:
                view_apps[wid] = view_apps.get(query.get("from"), app)
            return wid, view_apps.get(wid, app)

    def _rate_limited(ip):
        now = time.time()
        with fail_lock:
            arr = [t for t in fail_ips.get(ip, ()) if now - t < 60.0]
            if arr:
                fail_ips[ip] = arr
            else:
                fail_ips.pop(ip, None)
            return len(arr) >= 12

    def _record_fail(ip):
        now = time.time()
        with fail_lock:
            arr = [t for t in fail_ips.get(ip, ()) if now - t < 60.0]
            arr.append(now)
            fail_ips[ip] = arr

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _cookie_name(self):
            return f"peek_share_{self.server.server_address[1]}"

        def _is_loopback(self):
            ip = (self.client_address[0] or "").lower()
            return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _prefers_zh(self):
            return "zh" in (self.headers.get("Accept-Language") or "").lower()

        def _check_share_auth(self, q, overlay_style=False):
            hdr = self.headers.get("X-Peek-Share") or ""
            if hdr:
                ok = hmac.compare_digest(hdr, share_token)
                return ok, not ok
            qs = q.get("s") or ""
            if qs:
                ok = hmac.compare_digest(qs, share_token)
                # On overlay requests s carries drawing settings. A valid share
                # cookie must still be checked when that value isn't a token.
                if ok or not overlay_style:
                    return ok, not ok
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                cname = self._cookie_name()
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw_cookie)
                    if cname in c:
                        val = c[cname].value
                        ok = hmac.compare_digest(val, share_token)
                        return ok, bool(val) and not ok
                except Exception:
                    pass
            return False, bool(qs)

        def _send_share_denied(self, code=403, is_api=False, rate_limited=False):
            if is_api:
                msg = "too many failed attempts" if rate_limited else "share authentication required"
                self.send(code, json.dumps({"error": msg}), "application/json")
            else:
                self.send(code, _share_denied_html(self._prefers_zh(), rate_limited=rate_limited), "text/html; charset=utf-8")

        def send(self, code, body, ctype, cache=False, extra_headers=()):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            if share_token:
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "SAMEORIGIN")
            for hk, hv in extra_headers:
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            last_request[0] = time.time()
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            _, app = select_view(self, u, q)
            try:
                if share_token:
                    if u.path == "/api/share/health":
                        if self._is_loopback() and hmac.compare_digest(self.headers.get("X-Peek-Share") or "", share_token):
                            self.send(200, json.dumps({"ok": True, "id": share_id, "pid": os.getpid(), "version": VERSION}), "application/json")
                        else:
                            self._send_share_denied(403, is_api=True)
                        return
                    ip = self.client_address[0]
                    if _rate_limited(ip):
                        self._send_share_denied(429, is_api=u.path.startswith("/api/"), rate_limited=True)
                        return
                    if u.path.startswith("/s/") or (u.path == "/" and "s" in q):
                        cand = urllib.parse.unquote(u.path[3:].strip("/")) if u.path.startswith("/s/") else (q.get("s") or "")
                        if not cand or not hmac.compare_digest(cand, share_token):
                            _record_fail(ip)
                            self._send_share_denied(403, is_api=False)
                            return
                        sec = "; Secure" if getattr(self.server, "is_tls", False) else ""
                        ck = f"{self._cookie_name()}={share_token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000{sec}"
                        self.send(303, b"", "text/plain", extra_headers=(("Location", "/"), ("Set-Cookie", ck)))
                        return
                    styled = u.path in ("/api/ov/tile", "/api/ov/hit", "/api/ov/items", "/api/ov/item")
                    authed, bad = self._check_share_auth(q, overlay_style=styled)
                    if not authed:
                        if bad:
                            _record_fail(ip)
                        self._send_share_denied(403, is_api=u.path.startswith("/api/"))
                        return
                if u.path == "/":
                    # Values embedded in a script must not terminate the script element.
                    conf_dir = (app.public_outline if app.locked else app.outline_dir) or ""
                    conf_root = app.public_root if app.locked else app.root
                    self.send(200, PAGE.replace("__START__", json.dumps(app.start).replace("<", r"\u003c"))
                              .replace("__CONF__", json.dumps({"outlines": conf_dir,
                                                               "classes": app.project_classes,
                                                               "root": conf_root,
                                                               "locked": bool(app.locked)}).replace("<", r"\u003c"))
                              .replace("__HOST__", html.escape(app.host))
                              .replace("__BRAND__", html.escape(BRAND)), "text/html; charset=utf-8")
                elif u.path == "/api/list":
                    self.send(200, json.dumps(app.listing(q.get("p", ""), q.get("ov") == "1")), "application/json")
                elif u.path == "/api/ov/tile":
                    png = app.ov_tile(q["p"], q.get("s", ""), int(q["l"]), int(q["x"]), int(q["y"]))
                    self.send(200, png, "image/png", cache=True)
                elif u.path == "/api/ov/auto":
                    self.send(200, json.dumps(app.ov_auto(q["p"])), "application/json")
                elif u.path == "/api/ov/status":
                    ids = [i for i in q.get("ids", "").split(",") if i]
                    out = [(app.overlays.get(i).info() if app.overlays.get(i) else {"id": i, "state": "gone"}) for i in ids]
                    self.send(200, json.dumps(out), "application/json")
                elif u.path == "/api/ov/load":
                    self.send(200, json.dumps(app.ov_load(q["f"])), "application/json")
                elif u.path == "/api/ov/hit":
                    r = app.ov_hit(q["p"], q.get("s", ""), float(q["x"]), float(q["y"]), float(q.get("t", 4)))
                    self.send(200, json.dumps(r), "application/json")
                elif u.path == "/api/ov/items":
                    r = app.ov_items(q["p"], q.get("s", ""), int(q.get("limit", 500)))
                    self.send(200, json.dumps(r), "application/json")
                elif u.path == "/api/ov/item":
                    try:
                        selector = ({"ci": int(q["ci"]), "index": int(q.get("i", 0))}
                                    if "ci" in q else {"fi": int(q["fi"])})
                    except (KeyError, ValueError):
                        self.send(400, "invalid object index", "text/plain")
                        return
                    r = app.ov_item(q["p"], q.get("s", ""), q["oid"], copy_geom=q.get("copy") == "1", **selector)
                    self.send(200, json.dumps(r), "application/json")
                elif u.path == "/api/an/get":
                    self.send(200, json.dumps(app.an_get(q["p"])), "application/json")
                elif u.path == "/api/an/dirs":
                    self.send(200, json.dumps(app.an_dirs(q.get("p", ""))), "application/json")
                elif u.path == "/api/info":
                    self.send(200, json.dumps(app.info(q["p"])), "application/json")
                elif u.path == "/api/thumb":
                    self.send(200, app.thumb(q["p"]), "image/jpeg", cache=True)
                elif u.path == "/api/tile":
                    src = app.sources.get(app.resolve(q["p"]))
                    t = src.tile(int(q["l"]), int(q["x"]), int(q["y"]))
                    if t is None:
                        self.send(404, "", "text/plain")
                    else:
                        self.send(200, jpeg(t), "image/jpeg", cache=True)
                else:
                    self.send(404, "not found", "text/plain")
            except PermissionError as e:
                self.send(403, str(e), "text/plain")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send(500, json.dumps({"error": str(e)}), "application/json")
                except Exception:
                    pass

        def do_POST(self):                           # GeoJSON reference upload, or working annotation auto-save
            last_request[0] = time.time()
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            wid, app = select_view(self, u, q)
            try:
                if share_token:
                    if u.path == "/api/share/stop":
                        if self._is_loopback() and hmac.compare_digest(self.headers.get("X-Peek-Share") or "", share_token):
                            self.send(200, json.dumps({"ok": True}), "application/json")
                            if stop_cb:
                                threading.Thread(target=lambda: (time.sleep(0.05), stop_cb()), daemon=True).start()
                        else:
                            self._send_share_denied(403, is_api=True)
                        return
                    ip = self.client_address[0]
                    if _rate_limited(ip):
                        self.close_connection = True
                        self._send_share_denied(429, is_api=True, rate_limited=True)
                        return
                    authed, bad = self._check_share_auth(q)
                    if not authed:
                        if bad:
                            _record_fail(ip)
                        self.close_connection = True
                        self._send_share_denied(403, is_api=True)
                        return
                origin = self.headers.get("Origin")
                if share_token:
                    if origin:
                        oh = urllib.parse.urlparse(origin).netloc.lower()
                        hh = (self.headers.get("Host") or "").lower()
                        if not hh or oh != hh:
                            self.close_connection = True
                            self.send(403, json.dumps({"error": "cross-origin request blocked"}), "application/json")
                            return
                elif origin and urllib.parse.urlparse(origin).hostname not in ("127.0.0.1", "localhost", "::1"):
                    self.close_connection = True
                    self.send(403, json.dumps({"error": "cross-origin request blocked"}), "application/json")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                if u.path in ("/api/an/save", "/api/an/project", "/api/an/dir") and 0 < n <= 256 << 20:
                    req = json.loads(self.rfile.read(n))
                    if u.path == "/api/an/save":
                        res = app.an_save(req)
                    elif u.path == "/api/an/project":
                        res = app.an_project(req)
                    elif wid:
                        changed = copy.copy(app)
                        changed.project_classes = [dict(c) for c in app.project_classes]
                        res = changed.an_set_dir(req)
                        with view_lock:
                            view_apps[wid] = changed
                    else:
                        res = app.an_set_dir(req)
                    self.send(200, json.dumps(res), "application/json")
                    return
                max_up = (64 << 20) if app.locked else (4 << 30)
                if u.path != "/api/ov/upload" or n <= 0 or n > max_up:
                    self.close_connection = True     # the body was not read
                    lim_lbl = "64 MB" if app.locked else "4 GB"
                    self.send(400 if u.path == "/api/ov/upload" else 404,
                              json.dumps({"error": f"empty or too large ({lim_lbl} at most)"}), "application/json")
                    return
                data = self.rfile.read(n)
                name = os.path.basename(q.get("name") or "upload.geojson")
                self.send(200, json.dumps(app.overlays.from_bytes(data, name).info()), "application/json")
            except PermissionError as e:
                self.send(403, json.dumps({"error": str(e)}), "application/json")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send(500, json.dumps({"error": str(e)}), "application/json")
                except Exception:
                    pass
    return Handler


# ─── the page: folder browser + deep-zoom viewer (OpenSeadragon) ────────────────────
LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" fill="currentColor">
  <style>svg:root{color:#19191b}@media(prefers-color-scheme:dark){svg:root{color:#fafafa}}</style>
  <path d="M10 89V53C10 24 32 6 61 6h18q12 0 12 12v14c0 29-16 50-50 50q-9 0-3-8l8-10q1-2 5-3c12-3 21-16 20-35C45 25 31 39 31 60q0 7-5 14l-9 16q-7 9-7-1Z"/>
  <circle cx="51" cy="46" r="10"/>
</svg>"""

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__BRAND__ · __HOST__</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,__ICON__">
<script defer src="https://cdn.jsdelivr.net/npm/openseadragon@4.1.1/build/openseadragon/openseadragon.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/polygon-clipping@0.15.7/dist/polygon-clipping.umd.min.js"></script>
<style>
/* Shared chrome and control states */
:root {
  color-scheme:light;
  --bg:#fff; --paper:#fff; --sidebar:#f6f6f6; --active:#e6e6e7; --field:#f4f4f5; --hover:#efeff0; --thumb:#f2f2f3;
  --fg:#1c1c1e; --text:#39393c; --mute:#717177; --line:#e7e7e9; --edge:#dedee1;
  --accent:#0065cc; --tint:#eaf4ff; --ring:#78b5fa; --error:#b93249;
  --shadow:0 1px 3px #20274106,0 1px 2px #20274104;
  --lift:0 10px 24px -12px #24203e40,0 2px 4px #24203e08;
  --head:62px; --side:336px; --pad:clamp(24px,3vw,62px); --gap:18px;
}
:root.dark {
  color-scheme:dark;
  --bg:#1d1d1f; --paper:#242426; --sidebar:#181819; --active:#363639; --field:#303032; --hover:#37373a; --thumb:#151516;
  --fg:#f5f5f7; --text:#dedee1; --mute:#a6a6af; --line:#39393c; --edge:#49494d;
  --accent:#69b2ff; --tint:#19375a; --ring:#3497f9; --error:#ff90a3;
  --shadow:0 1px 2px #0001; --lift:0 8px 16px #0003;
}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;background:var(--bg);color:var(--fg)}
body{font:14px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
button,input,select{color:inherit;font:inherit;accent-color:#007aff}
button,select,input:is([type=checkbox],[type=range],[type=color]){cursor:pointer}
button,.control{display:inline-flex;align-items:center;justify-content:center;gap:7px;flex:none;height:34px;
  font-weight:500;font-size:13px;border:1px solid transparent;background:none;color:var(--text);border-radius:8px;padding:0 10px;white-space:nowrap}
button{transition:background .13s,color .13s,border-color .13s}
button:hover:enabled,.control:hover{background:var(--hover);color:var(--fg)}
button:active:enabled{background:var(--line)}
button:disabled{opacity:.42;cursor:default}
button.on,button.on:hover:enabled,.control.on{color:var(--accent);background:var(--tint)}
button.pri,.dirty#dsave{background:#0071e3;color:white;border-color:transparent}
button.pri:hover:enabled,.dirty#dsave:hover{background:#005fbe}
button.square{width:34px;padding:0}
button.outline,.control{border-color:var(--edge);background:var(--paper);box-shadow:var(--shadow)}
input[type=search],input:not([type]),.antools select{border:1px solid var(--edge);background:var(--paper);min-width:0;border-radius:8px;padding:6px 10px}
input::placeholder{color:var(--mute)}
:focus-visible,.control:focus-within,.search:focus-within{outline:2px solid var(--ring);outline-offset:2px}
[hidden]{display:none!important}
a{color:inherit;text-decoration:none}
h1,h2,h3,p{margin:0}
.ico{width:18px;height:18px;flex:none;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linejoin:round;stroke-linecap:round;pointer-events:none}
.trunc,.cn,.ang,.ovn,.mh .path,.name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sub{font-size:12px;line-height:1.55;color:var(--mute);overflow-wrap:anywhere}
.err{color:var(--error)}
.sp{flex:1}
.vline,.dsep{height:20px;width:1px;background:var(--line);flex:none}
kbd{font-weight:500;font-family:inherit;font-size:12px;border:1px solid var(--edge);background:var(--paper);
  color:var(--mute);padding:0 5px;border-radius:5px;min-width:20px;text-align:center;box-shadow:0 1px 1px #10182708}
[data-tip="rotl"] .ico{transform:scaleX(-1)}
#xf-fv .ico,.flip-v{transform:rotate(90deg)}
header,.top,.brand,.host,.crumbs,.search,.actions,.tools,.switch,.section-title,.folder,.meta,.details,.tag,.pager,.fileinfo,.dock,.row,.drow,.mh{
  display:flex;align-items:center}
header{position:sticky;top:0;z-index:15;height:var(--head);background:var(--paper);border-bottom:1px solid var(--line);
  padding:0 max(var(--pad),calc(50% - 880px));gap:16px}
.top{gap:18px;flex:1;min-width:0}
.brand{gap:6px;font-size:22px;font-weight:650;letter-spacing:-.85px;line-height:1.25;min-width:0}
.brand svg{width:33px;height:33px;flex:none}
.crumbs{gap:9px;min-width:0;flex:1;overflow-x:auto;scrollbar-width:none;margin-left:-6px;font-size:13px;color:var(--mute)}
.crumbs::-webkit-scrollbar{display:none}
.crumbs a{white-space:nowrap;max-width:28vw;overflow:hidden;text-overflow:ellipsis;flex:none;padding:4px 1px}
.crumbs a:hover{color:var(--accent)}
.crumbs a:last-child{font-weight:520;color:var(--fg)}
.crumbs .ico{width:14px;color:var(--mute);opacity:.75}
.search{gap:9px;height:36px;width:clamp(210px,21vw,340px);flex:none;background:var(--field);border:1px solid transparent;
  color:var(--mute);padding:0 9px 0 12px;border-radius:9px}
.search input[type=search]{width:100%;padding:0;background:transparent;color:var(--fg);border:none;outline:none;font-size:13px}
.search:focus-within{border-color:var(--ring);background:var(--paper);outline-color:var(--tint);outline-offset:0}
.search:focus-within kbd,.search input:not(:placeholder-shown)+kbd{display:none}
.actions{gap:4px}
.actions button{color:var(--mute)}
.actions .ico{width:19px;height:19px}

/* The file sidebar collapses out of the image workspace. */
body{--rail:clamp(202px,16.5vw,252px);padding-left:var(--rail)}
body.viewing,body.collapsed{padding-left:0}
#sidebar{position:fixed;inset:0 auto 0 0;z-index:18;display:flex;flex-direction:column;width:var(--rail);
  background:var(--sidebar);border-right:1px solid var(--line)}
.viewing #sidebar,.collapsed #sidebar,body:not(.collapsed) #showSide{display:none}
.side-head{height:var(--head);padding:0 15px 0 22px;display:flex;gap:8px;align-items:center;justify-content:space-between}
.side-head button,.top button,#refresh{color:var(--mute)}
.side-head .ico,.top button .ico{width:19px;height:19px}
.side-scroll{overflow:auto;padding:10px 12px;flex:1}
.side-scroll h2{margin:15px 12px 7px;color:var(--mute);font-size:12px;letter-spacing:.005em;font-weight:510}
.side-scroll nav+nav{margin-top:30px}
.side-scroll button,.side-scroll a{display:flex;width:100%;height:37px;padding:0 12px;align-items:center;justify-content:flex-start;
  border-radius:9px;gap:11px;font-size:14px;font-weight:430;color:var(--text);margin-bottom:3px;border:none}
.side-scroll .ico{width:17px;height:17px;stroke-width:1.75}
.side-scroll button:hover:enabled,.side-scroll a:hover{background:var(--hover)}
.side-scroll button.on,.side-scroll button.on:hover:enabled{background:var(--active);color:var(--fg);font-weight:510}
.side-scroll button.on .ico{color:var(--accent)}
#recent a{font-size:13px}
#recent a .ico{color:var(--mute)}
.host{margin:0 15px;padding:17px 9px 21px;gap:12px;border-top:1px solid var(--line);min-width:0;font-size:13px;color:var(--text);font-weight:500}
.host i{display:flex;position:relative;color:var(--mute)}
.host i:after{content:"";position:absolute;width:6px;height:6px;right:-2px;bottom:0;border-radius:50%;background:#25b580;box-shadow:0 0 0 2px var(--sidebar)}
#parent:disabled{opacity:.34}
#scrim{display:none}

/* Folder browser */
main{max-width:calc(1760px + 2 * var(--pad));margin:0 auto;padding:32px var(--pad) 48px}
.tools{gap:10px;flex-wrap:wrap;margin-bottom:26px}
h1{font-size:27px;font-weight:660;letter-spacing:-.035em;margin-right:auto;line-height:1.3}
.control{height:36px;position:relative;gap:8px;padding:0 11px}
.control .ico{width:16px}
.control i{display:flex;color:var(--mute)}.control i .ico{width:13px}
.control select{position:absolute;inset:0;opacity:0;width:100%;height:100%}
.switch{padding:3px;background:var(--hover);border:1px solid transparent;border-radius:9px;gap:2px}
.switch button{color:var(--mute);width:32px;height:28px;border-radius:6px}
.switch button.on,.switch button.on:hover{background:var(--paper);color:var(--fg);box-shadow:0 1px 3px #0002}
.section-title{font-weight:620;gap:8px;font-size:15px;letter-spacing:-.01em;margin-bottom:13px}
.section-title span{font-size:12px;line-height:20px;font-weight:510;background:var(--hover);color:var(--mute);border-radius:6px;padding:0 6px;font-variant-numeric:tabular-nums}
section+section{margin-top:32px}
.cards{display:grid;gap:var(--gap);grid-template-columns:repeat(auto-fill,minmax(min(214px,100%),1fr))}
.card{min-width:0;background:var(--paper);overflow:hidden;box-shadow:var(--shadow);border:1px solid var(--line);
  border-radius:12px;transition:box-shadow .16s,border-color .16s,transform .16s;scroll-margin:calc(var(--head) + 14px) 0 20px}
.card:hover,.card:focus-visible{box-shadow:var(--lift);border-color:var(--ring);transform:translateY(-2px)}
.folder{padding:14px 16px;gap:13px}
.folder .ico{width:16px;color:var(--mute);margin-left:auto}
.folder-art{width:35px;height:32px;flex:none}
.thumb{display:grid;place-items:center;position:relative;background:var(--thumb);aspect-ratio:1.5;overflow:hidden}
.thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
.thumb>.ico{height:32px;width:32px;color:var(--mute)}
.meta{padding:12px 14px;gap:5px 8px;display:grid;grid-template-columns:minmax(0,1fr) auto;border-top:1px solid var(--line)}
.description{display:contents}
.name{grid-column:1/-1}
.name{font-weight:520;line-height:1.4;letter-spacing:-.01em}
.details{min-height:21px;font-size:12px;color:var(--mute);gap:8px;white-space:nowrap;font-variant-numeric:tabular-nums}
.details:before{content:"";order:1;width:3px;height:3px;border-radius:50%;background:currentColor;opacity:.65}
.details .size{order:2}
.tag{gap:5px;background:var(--tint);color:var(--accent);padding:2px 6px;font-size:11px;font-weight:510;border-radius:6px}
.tag .ico{width:13px;height:13px}
.file{container-type:inline-size}
@container (max-width:230px){
  .tag .ico{display:none}
  .details{gap:5px;font-size:11px}
  .tag{font-size:10px}
}
@container (max-width:180px){
  .tag{padding-inline:4px;font-size:9px}
  .details{gap:4px}
  .details span:first-child,.details:before{display:none}
}
.list .cards{display:block;background:var(--paper);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow)}
.list .card{display:flex;align-items:center;gap:14px;background:none;border-radius:0;border:none;box-shadow:none;padding:9px 16px}
.list .card:first-child{border-radius:12px 12px 0 0}
.list .card:last-child{border-radius:0 0 12px 12px}
.list .card+.card{border-top:1px solid var(--line)}
.list .card:hover,.list .card:focus-visible{background:var(--field);transform:none}
.list .thumb,.list .folder-art{width:54px;height:36px;border-radius:5px;flex:none}
.list .folder-art{padding:4px}
.list .meta{display:flex;padding:0;border:none;flex:1;min-width:0;flex-direction:row-reverse;justify-content:flex-start;gap:24px}
.list .name{flex:1}
.list .file .name{order:1}
.list .details{margin:0;justify-content:space-between;width:164px}
.list .details:before{display:none}
.empty{display:flex;flex-direction:column;align-items:center;gap:14px;color:var(--mute);padding:clamp(56px,14vh,160px) 18px;
  text-align:center;overflow-wrap:anywhere}
.empty>.ico{width:42px;height:42px;stroke-width:1.35;color:var(--accent)}
.empty a{font-weight:510;color:var(--accent)}
.empty.err{color:var(--error)}

/* Image workspace. The two SVG canvases and OpenSeadragon share one rectangle. */
.viewing{--head:62px;overflow:hidden;--inset:0px}
.viewing.ovopen{--inset:var(--side)}
.viewing .top,.viewing .search,.viewing main,#viewer,.hud,.btns,.ovp,.adjp,.dbar{display:none}
.viewing header{padding:0 16px;gap:8px}
.viewing #viewer{position:fixed;inset:var(--head) var(--inset) 0 0;display:block;background:#181a21}
#osd,#sel,#edit{position:absolute;inset:0;width:100%;height:100%}
#sel,#edit{pointer-events:none}
body.drawing #osd{cursor:crosshair}
#osd .navigator{margin:0 16px 16px 0!important;border:1px solid #ffffff54!important;border-radius:8px;overflow:hidden;box-shadow:0 3px 14px #0003}
.viewing .btns{display:flex;flex:1;align-items:center;min-width:0;gap:5px}
.btns .vline{margin:0 6px}
.fileinfo{flex:1;min-width:0;gap:12px;margin:0 10px 0 6px}
.fileinfo .trunc{flex:1}
#title{display:block;font-size:14px;font-weight:600}
#dims{display:block;color:var(--mute);font-size:12px;font-variant-numeric:tabular-nums}
.pager{gap:3px;color:var(--mute);margin-right:auto}
#index{font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap;padding:0 4px}
#index b{color:var(--fg);font-weight:510}
.viewing .actions{border-left:1px solid var(--line);padding-left:8px}
.viewing.ovopen #layerbtn,.viewing.adjopen #adjbtn{color:var(--accent);background:var(--tint)}
#adjbtn.modified:after{content:"";width:6px;height:6px;background:var(--accent);border-radius:50%}
#ovchip{font-size:11px;line-height:19px;color:var(--accent);padding:0 5px;border-radius:5px;background:var(--tint)}
.ovopen #ovchip{background:var(--paper)}
.viewing .hud{display:flex;position:fixed;bottom:20px;left:0;right:var(--inset);pointer-events:none;justify-content:center;z-index:9}
.dock,#scale,#xfchip{pointer-events:auto;color:#f6f7fc;background:#1b1e27ed;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border:1px solid #ffffff26;box-shadow:0 4px 18px #0003;border-radius:13px;padding:5px;gap:3px}
.dock .vline{background:#ffffff30;margin:0 4px}
.dock button,#xfchip{color:inherit}
.dock button:hover:enabled,#xfchip:hover{background:#373b49;color:white}
.dock button.on{color:#78bcff;background:#197fde38}
#zoom{min-width:64px;padding:0 4px;font-variant-numeric:tabular-nums}
#scale,#xfchip{position:absolute;left:16px;bottom:0;padding:6px 10px;border-radius:8px;font-size:12px;color:#fff}
#scale:not([hidden])+#xfchip{bottom:42px}
#scalebar{display:inline-block;vertical-align:middle;height:7px;border:solid white;border-width:0 1px 2px;margin:0 8px 4px 0}
#viewerState{position:absolute;inset:0;display:grid;align-content:center;justify-items:center;gap:14px;
  color:#d7dbe7;text-align:center;padding:24px;overflow-wrap:anywhere;background:#181a21}
#viewerState button{color:#fff;background:#373b49}
#viewerState button:hover{background:#44485a}

/* Drawing tools and image adjustments */
.viewing.annot .dbar,.viewing.adjopen .adjp,.viewing.ovopen .ovp{display:flex;flex-direction:column}
.dbar,.adjp{position:fixed;top:calc(var(--head) + 14px);z-index:11}
.dbar{container-type:inline-size;left:14px;right:calc(var(--inset) + 14px);pointer-events:none;gap:6px;align-items:flex-start}
.adjopen .dbar{right:calc(var(--inset) + 354px)}
.dbar>.drow,.dhint,.adjp{pointer-events:auto;background:var(--paper);border:1px solid var(--line);box-shadow:var(--lift);border-radius:12px}
.dbar>.drow{max-width:100%;padding:5px;gap:3px}
.drow .history{display:flex;gap:3px}
.dbar button{height:32px;padding-inline:8px;gap:5px}
.dbar .square{width:32px}
.dbar .ico{width:17px}
.dsep{margin:0 2px}
#dcls{position:relative;min-width:0;gap:3px;overflow:auto;scrollbar-width:thin}
@container (max-width:980px){
  .dbar button[data-tool]>span{display:none}
}
@container (max-width:680px){
  .dbar>.drow{flex-wrap:wrap}
  #dcls{order:1;max-width:100%;flex-basis:100%}
}
#dcls button{max-width:205px}
#dcls:empty,.dbar input,.dbar.adding #dadd{display:none}
.dbar.adding input{display:block;height:32px;width:130px}
.dbar kbd{font-size:10px;min-width:auto;padding:0 3px}
.dhint{padding:6px 10px;max-width:min(710px,100%);font-size:12px;color:var(--text);border-radius:8px;overflow-wrap:anywhere}
.dhint:empty{display:none}
.adjp{right:calc(var(--inset) + 14px);width:min(326px,calc(100vw - 28px));max-height:calc(100vh - var(--head) - 28px);
  overflow:auto;z-index:12;gap:14px;padding:14px 17px 18px;font-size:13px}
.adjp label{display:grid;grid-template-columns:68px minmax(60px,1fr) 44px;align-items:center;gap:10px;color:var(--text)}
input[type=range]{width:100%;min-width:0;padding:0;margin:0;height:18px;appearance:none;
  background:linear-gradient(to right,#0a84ff var(--progress),var(--edge) var(--progress)) center / 100% 4px no-repeat}
input[type=range]::-webkit-slider-thumb{appearance:none;width:15px;height:15px;border:1px solid #0001;border-radius:50%;
  background:white;box-shadow:0 1px 4px #0003}
input[type=range]::-moz-range-thumb{width:14px;height:14px;border:1px solid #0001;border-radius:50%;background:white;box-shadow:0 1px 4px #0003}
@media(forced-colors:active){
  input[type=range],input[type=range]::-webkit-slider-thumb{appearance:auto}
}
.adjp .v,.ovo output{color:var(--mute);font-size:12px;font-variant-numeric:tabular-nums;text-align:right}
.row{gap:6px;flex-wrap:wrap}
.row strong{font-size:14px;font-weight:600}
.adjp .sep{height:1px;background:var(--line);margin:2px 0}
.adjp .orient button{padding:0 6px;gap:4px;flex:1}
.adjp .orient .ico{width:15px}
.adjp .row button[data-t=reset]{color:var(--accent)}

/* Layers, class controls and annotation inspector */
.ovp{position:fixed;right:0;top:var(--head);bottom:0;width:var(--side);z-index:12;overflow:hidden;
  background:var(--paper);border-left:1px solid var(--line);font-size:13px;--gutter:16px;--area:78px;--score:49px;--target:19px}
.ovh,.tabs,.panel-actions,.ovtools,.antools,.file-line,.toggle-row,.ovg,.ovc,.anr,.anclsr,.ovo label,.sel-head,.sel-footer{display:flex;align-items:center;gap:7px;min-width:0}
.ovh{padding:12px var(--gutter);gap:6px;flex:none}
.tabs{flex:1;background:var(--field);border-radius:10px;gap:2px;padding:3px}
.tabs button{flex:1;min-width:0;font-weight:540;gap:6px;height:30px;padding:0 5px;color:var(--mute);border-radius:7px}
.tabs button.on,.tabs button.on:hover:enabled{background:var(--paper);color:var(--fg);box-shadow:0 1px 3px #0000001a,0 0 0 1px #00000005}
.ovp .ico{width:16px;height:16px}
.ovp .square{height:28px;width:28px;color:var(--mute);border-radius:7px}
.ovp i:has(.ico){display:inline-flex;align-items:center;color:var(--mute)}
.pane{display:flex;flex-direction:column;flex:1;min-height:0;overflow:hidden}
.panel-scroll{flex:1;min-height:0;overflow:auto;padding:0 var(--gutter) 14px;scrollbar-width:thin}
.ovp button:not(.tabs button,.square,.locate,.ovroir){font-size:12px;height:28px;padding:0 7px;border-radius:7px}
.adjp button{font-size:12px;height:30px;padding:0 9px;border-radius:7px}
.panel-actions,.ovtools,.antools{min-height:32px;color:var(--mute);gap:4px}
.ovtools{gap:0}
.panel-actions .pane-heading{color:var(--fg);font-weight:600;font-size:13.5px;letter-spacing:-.15px}
.count,.cc{font-size:12px;color:var(--mute);font-variant-numeric:tabular-nums;white-space:nowrap}
.count{margin-left:3px}
.ovp .panel-actions button,.ovp .ovtools button{color:var(--mute)}
.ovp .subtle[aria-expanded=true]{background:var(--field);color:var(--fg)}
.panel-scroll input[type=search]{width:100%;margin:6px 0}
.ins-section{border-top:1px solid var(--line);padding-top:10px;margin-top:12px}
.file-line{gap:8px;min-height:36px;border-radius:9px;background:var(--field);color:var(--text);padding:4px 5px 4px 10px;margin:5px 0 8px}
.file-line .trunc{flex:1;line-height:1.6;font-weight:480}
.file-line :is(.ico,.sw){flex:none}
.file-line .count{margin:0}
.file-line .x{width:22px;height:24px}
.file-line .x .ico{width:14px;height:14px}
.file-line .lnk{color:var(--accent)}
.file-line .err,.file-line .sub{width:100%}
.file-line:has(.err){flex-wrap:wrap}
#ovfiles .empty,#anlist .empty{font-size:13px;padding:18px 4px;color:var(--mute);gap:8px}
#ovfiles .empty .ico,#anlist .empty .ico{width:22px;height:22px}
.toggle-row,.ovo label{color:var(--text);cursor:pointer}
.antools{flex-wrap:wrap}
.antools .toggle-row+.toggle-row{margin-left:8px}
.ovo{display:grid;grid-template-columns:1fr 1fr;gap:10px 6px;color:var(--text);margin:10px 0}
.ovo .wide{grid-column:1/-1;white-space:nowrap}
.ovo .wide span{width:80px}
.ovo output{width:39px;text-align:right;font-variant-numeric:tabular-nums}
.ovo input[type=range]{min-width:0;flex:1}
.ovp input[type=checkbox]{width:14px;height:14px;flex:none;margin:0;appearance:none;border-radius:4px;border:1.25px solid var(--mute);display:grid;place-content:center}
.ovp input[type=checkbox]:is(:checked,:indeterminate){background:var(--accent);border-color:var(--accent)}
.ovp input[type=checkbox]:checked::before{content:"";width:7px;height:3px;border:solid var(--paper);border-width:0 0 1.75px 1.75px;transform:translateY(-1px) rotate(-45deg)}
.ovp input[type=checkbox]:indeterminate::before{content:"";width:8px;height:1.5px;border:none;background:var(--paper);transform:none}
.ovp input[type=color]{width:12px;height:12px;background:none;border:none;flex:none;padding:0}
.ovp input[type=color]::-webkit-color-swatch-wrapper{padding:0}
.ovp input[type=color]::-webkit-color-swatch{border:none;border-radius:50%}
.ovcl{max-height:42vh;overflow:auto;scrollbar-width:thin;user-select:none;-webkit-user-select:none;scroll-padding:26px 0 4px}
.ovp summary{cursor:pointer;list-style:none}
.ovp summary::-webkit-details-marker{display:none}
.ovp details:not([open])>summary i{transform:rotate(-90deg)}
.anr,.ovc,.ovg,.anclsr,.ovp button.ovroir{padding:3px 5px;min-height:35px;gap:7px;border-radius:8px;min-width:0}
.ovg{font-weight:570}
.ovg .cc{font-weight:450}
.ovp .ovg button.tw{padding:0;width:12px;color:var(--mute)}
.ovc.in{padding-left:24px}
.ovc:hover,.anr:hover,.anclsr:hover,.ovp button.ovroir:hover:enabled{background:var(--field)}
.anr.on,.ovc.on,.anclsr.on,.ovp button.ovroir.on,.ovp button.ovroir.on:hover:enabled{background:var(--tint);color:var(--fg)}
.cn{flex:1}
.sw{display:inline-block;width:12px;height:12px;border-radius:4px;flex:none}
.ovp .sw{border-radius:50%}
.anclsr{cursor:pointer}
.anclsr kbd{font-size:11px;min-width:17px;color:var(--mute);line-height:16px}
.anclsr .xcls{opacity:0}
.anclsr .xcls:is(:hover,:focus-visible){color:var(--error)}
.anclsr:is(:hover,:focus-within) .xcls{opacity:1}
@media (hover:none){.anclsr .xcls{opacity:1}}
#newClassRow{margin-top:6px}
#annewcls{min-width:0;flex:1}
#anstatus.ok,#dsave.ok{color:var(--mute)}
#anstatus.saving,#dsave.saving,#anmsg,#andirty{color:var(--accent)}
#anstatus.err,#dsave.err{color:var(--error);cursor:pointer}
#anstatus:empty,#anmsg:empty,#andirty:empty,#ovroimsg:empty{display:none}
#anmsg,#anerror,#ovLocateError,#ovroimsg{margin:6px 0;overflow-wrap:anywhere}
#ovroitools{gap:6px;justify-content:flex-end}
#ovrf{flex:1;min-width:0}
.ovp button.locate,.ovp button.ovroir,.metric-head{
  flex:1;min-width:0;text-align:left;justify-content:flex-start;gap:6px;height:auto;padding:0;border:none;
  background:transparent;color:inherit;font:inherit;font-variant-numeric:tabular-nums}
.ovp button.locate{min-height:29px}
.ovp button.ovroir{width:100%;padding:5px}
.metric-head{display:flex;align-items:center;padding:4px 5px;position:sticky;top:0;z-index:1;background:var(--paper);font-size:11.5px;color:var(--mute)}
.metric-head .cn{padding-left:21px}
.metric-area,.score,.metric-head span:not(.cn){font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.ovcl .metric-area,.metric-head .area-col{width:var(--area);flex:none}
.ovcl .score-wrap,.metric-head .score-col{width:var(--score);flex:none;text-align:right}
.ovcl .metric-area{color:var(--text);font-size:12.5px}
.unit{color:var(--mute);font-weight:440;font-size:.9em}
.ovcl .score{display:inline-flex;align-items:center;justify-content:center;font-weight:550;min-width:45px;
  color:var(--fg);background:var(--field);font-size:12px;line-height:21px;border-radius:6px;padding:0 4px}
.ovcl :is(.on,:hover)>.score-wrap .score,.ovcl .on .score{background:var(--paper)}
.ovcl .on .score{color:var(--accent)}
.ovp .locate .ico,.ovp .ovroir .ico,.target-col{width:var(--target);height:15px;flex:none;color:var(--mute)}
.locate[aria-current=true] .ico,.locate:is(:hover,:focus-visible) .ico,.ovroir.on .ico{color:var(--accent)}
.locate[aria-busy=true] .ico{opacity:.42}
.ovcl .rk{font-variant-numeric:tabular-nums;color:var(--mute);font-weight:500;margin-right:4px}
.ovcl .on .rk{color:var(--accent)}
.selection{flex:none;max-height:44%;overflow:auto;min-width:0;border-top:1px solid var(--line);padding:15px var(--gutter) 14px;
  background:var(--paper);scrollbar-width:thin}
.selection:empty{display:none}
.sel-head{gap:8px}
.selection-title{min-width:0;flex:1;font-size:15px;font-weight:610;letter-spacing:-.2px}
.selection-title .rk{color:var(--mute);font-variant-numeric:tabular-nums;margin-right:5px}
.sel-numbers{display:flex;align-items:stretch;margin:13px 0 10px}
.sel-number{min-width:0;flex:1;display:flex;flex-direction:column;gap:2px;align-items:flex-start}
.sel-number+.sel-number{border-left:1px solid var(--line);padding-left:18px;flex:.76}
.sel-number .caption{font-weight:500;font-size:12px;color:var(--mute)}
.sel-number :is(.metric-area,.score){font-size:21px;font-weight:580;letter-spacing:-.6px}
.sel-number .metric-area{max-width:100%;white-space:normal;overflow-wrap:anywhere;text-align:left}
.sel-number .unit{font-size:13px;letter-spacing:0}
.score-track{display:block;height:3px;width:100%;max-width:90px;background:var(--active);border-radius:3px;margin-top:2px}
.score-track i{display:block;height:100%;background:var(--accent);border-radius:inherit;vertical-align:top}
.sel-footer{position:relative;display:block;min-height:30px}
.sel-footer summary{display:inline-flex;gap:5px;align-items:center;height:30px;color:var(--mute);font-size:12px}
.sel-footer summary:hover{color:var(--fg)}
.sel-footer summary .ico{width:14px}
.copyrow{position:absolute;right:0;top:0}
.ovp .copyrow button{color:var(--paper);background:var(--fg);border-radius:9px;font-weight:510}
.ovp .copyrow button:hover:enabled{color:var(--paper);background:var(--text)}
.copyrow .ico{width:14px;height:14px}
.selection dl{margin:8px 0 0;font-size:12px;user-select:text;-webkit-user-select:text}
.selection dl div{display:grid;grid-template-columns:minmax(64px,1fr) 1.8fr;gap:12px;border-top:1px solid var(--line);padding:7px 0}
.selection :is(dt,dd){overflow-wrap:anywhere;margin:0;min-width:0}
.selection dt{color:var(--mute)}
.selection dd{text-align:right;font-variant-numeric:tabular-nums}
#drop{position:fixed;inset:var(--head) 0 0 0;z-index:20;display:none;align-items:center;justify-content:center;pointer-events:none;
  background:#19172be0;border:3px dashed #81bbff;color:#fff;font-size:20px;font-weight:600}

/* Keyboard help and server file picker */
dialog{width:min(540px,92vw);max-height:82vh;overflow:auto;padding:0;border-radius:16px;background:var(--paper);color:var(--fg);
  border:1px solid var(--line);box-shadow:0 24px 80px #0d0e243d}
dialog::backdrop{background:#10131f73;backdrop-filter:blur(3px)}
.mh{position:sticky;top:0;z-index:1;gap:10px;padding:13px 16px 13px 22px;background:var(--paper);border-bottom:1px solid var(--line)}
.mh h2{font-size:16px;letter-spacing:-.015em;font-weight:600}
.mh .path{color:var(--mute);font-size:12px;flex:1}
.pk{padding:8px}
.pk button{display:flex;width:100%;justify-content:flex-start;min-height:36px;height:auto;white-space:normal;overflow-wrap:anywhere;text-align:left}
.pk .ico{color:var(--accent)}
.pk .sub{margin-left:auto;flex:none}
#shortcuts{padding:16px 22px 24px;display:grid;grid-template-columns:1fr 1fr;gap:18px 32px}
#shortcuts h3{font-size:13px;font-weight:600;color:var(--accent);margin-bottom:7px}
#shortcuts p{display:flex;align-items:center;gap:4px;font-size:13px;min-height:30px;color:var(--text)}
#shortcuts kbd:first-of-type{margin-left:auto}

@media(min-width:1300px){
  .fileinfo{flex:0 1 calc(50vw - 158px)}
}
@media(max-width:1120px){
  :root{--gap:14px;--side:310px}
  .cards{grid-template-columns:repeat(auto-fill,minmax(min(205px,100%),1fr))}
  .btns button{padding:0 7px}
  .btns .vline{margin:0 2px}
  .ovp{--gutter:12px}
}
@media(max-width:960px){
  body{padding-left:0;--rail:232px}
  body:not(.collapsed,.viewing) #scrim{display:block;position:fixed;inset:0;z-index:17;background:#11131b40}
  .side-head{height:58px}
}
@media(max-width:940px){
  .viewing header{padding:0 10px}
  .ovopen #osd .navigator{margin-bottom:76px!important}
  .btns button .caption{display:none}
  .viewing .actions{gap:1px}
  .top{gap:13px}
  .hud #scale,.hud #xfchip{bottom:56px}
  #scale:not([hidden])+#xfchip{bottom:94px}
}
@media(max-width:760px){
  :root{--pad:16px;--head:58px;--gap:12px;--side:min(310px,90vw)}
  header{gap:8px}
  .brand{font-size:20px}
  .brand svg{width:27px}
  .top{gap:5px}
  .crumbs{margin-left:0;gap:6px}
  .crumbs a{max-width:21vw}
  .search{width:32vw}
  .actions{gap:0}
  .tools{gap:6px;margin-bottom:20px}
  .control{padding-inline:8px;gap:5px}
  h1{font-size:23px}
  main{padding-top:22px}
  .cards{grid-template-columns:repeat(auto-fill,minmax(min(170px,100%),1fr))}
  .meta,.folder{padding:10px;gap:6px}
  .name{font-size:13px}
  .details{gap:5px;font-size:11px}
  .tag{font-size:10px;padding:3px 5px}
  .tag .ico{display:none}
  .list .meta{gap:12px}
  .list .details{width:110px}
  .viewing.ovopen{--inset:0px}
  .viewing.adjopen .dbar{right:14px}
  .viewing.annot.adjopen .adjp{top:auto;bottom:84px;max-height:48vh}
  .ovp{box-shadow:-10px 0 25px #0002}
  .viewing .actions,.btns .vline{display:none}
  .fileinfo{margin:0 3px}
  .pager{gap:0}
  .viewing .btns{gap:1px}
  .btns button{padding-inline:5px}
  .btns button.square{width:30px}
}
@media(max-width:560px){
  :root{--head:104px}
  header{align-content:center;flex-wrap:wrap}
  .search{order:3;width:100%}
  .crumbs a{max-width:36vw}
  .tools h1{flex-basis:100%;margin-bottom:10px}
  .switch{margin-left:auto}
  .cards{grid-template-columns:repeat(auto-fill,minmax(min(148px,100%),1fr))}
  .meta{padding:9px}
  .tag{font-size:9px;padding-inline:4px}
  .list .meta{align-items:center;padding:0}
  .list .description{display:block;flex:1;order:1}
  .list .details{margin-top:2px;justify-content:start}
  .list .card{padding-inline:10px;gap:10px}
  .viewing{--head:88px}
  .viewing .btns{flex-wrap:wrap;justify-content:center;column-gap:6px}
  .btns .pager{margin:0}
  .fileinfo{flex:1 1 calc(100% - 165px)}
  .dock{gap:0;padding:3px}
  #osd .navigator{margin:0 10px 66px 0!important}
  #shortcuts{grid-template-columns:1fr}
  .dbar>.drow{max-height:28vh;overflow:auto}
  .dhint{max-height:65px;overflow:auto}
}
@media(prefers-reduced-motion:no-preference){
  @keyframes inspectorIn{from{opacity:.5;transform:translateX(6px)}}
  @keyframes toolIn{from{opacity:0;transform:translateY(-4px)}}
  .viewing.ovopen .ovp{animation:inspectorIn .17s ease-out}
  .viewing.annot .dbar,.viewing.adjopen .adjp,dialog[open]{animation:toolIn .14s ease-out}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{transition:none!important}
  .card:hover,.card:focus-visible{transform:none}
}

#dirpick .setup{padding:14px;display:grid;gap:12px;border-bottom:1px solid var(--line)}
#dirpick input{flex:1;min-width:0;height:34px}
#dirpick .row{gap:8px;flex-wrap:wrap}
#dpksug:empty{display:none}
#wsbtn{color:var(--text);font-size:13px}
#anchip{font-size:11px;color:var(--accent)}
#wsbtn[hidden],#goFolder[hidden]{display:none}
.divider{position:fixed;top:0;bottom:0;width:10px;z-index:19;touch-action:none;cursor:col-resize;outline:none}
.divider::after{content:"";position:absolute;inset:0 4px;border-radius:2px;transition:background .12s}
.divider:is(:hover,:focus-visible,.dragging)::after{background:var(--accent)}
body.resizing,body.resizing *{cursor:col-resize!important;user-select:none;-webkit-user-select:none}
#galleryResize{left:calc(var(--rail) - 5px)}
.viewing #galleryResize,.collapsed #galleryResize,#inspectorResize{display:none}
.viewing.ovopen #inspectorResize{display:block;top:var(--head);right:calc(var(--side) - 5px)}
.ovp{container-type:inline-size}
@container (max-width:320px){
  .ovp .square{width:25px}
  .ovh,.tabs,.ovtools,.antools{gap:2px}
  .tabs button{font-size:12px;padding-inline:4px}
  .tabs .ico{display:none}
  .panel-actions,.ovc,.ovg,.anr{gap:5px}
  .ovp .ovtools button:not(.square){padding-inline:4px}
  .ovc.in{padding-left:16px}
  .panel-scroll{--area:71px;--score:44px;--target:16px}
  .ovp .ovcl :is(button.locate,button.ovroir),.metric-head{gap:4px}
  .ovcl .metric-area{font-size:12px}
  .ovcl .score{min-width:42px}
  .sel-number :is(.metric-area,.score){font-size:18px}
  .sel-number+.sel-number{padding-left:12px}
  .ovo label{flex-wrap:wrap}
}
@container (max-width:296px){
  .panel-scroll,.ovh,.selection{padding-inline:10px}
  .ovcl .metric-head{display:none}
  .ovp button.locate:has(.metric-area),.ovp button.ovroir:has(.metric-area){
    display:grid;grid-template-columns:minmax(0,1fr) auto var(--target);grid-template-rows:auto auto;row-gap:0;padding-block:2px}
  .ovcl .locate:has(.metric-area) .cn,.ovcl .ovroir:has(.metric-area) .cn{grid-column:1;grid-row:1}
  .ovcl .metric-area{grid-column:1;grid-row:2;text-align:left;width:auto;color:var(--mute)}
  .ovcl :is(.locate,.ovroir):has(.metric-area) .score-wrap{grid-column:2;grid-row:1/3;justify-self:end}
  .ovcl :is(.locate,.ovroir):has(.metric-area) .ico{grid-column:3;grid-row:1/3}
  .ovcl .ovroir:has(.metric-area) .sw{display:none}
  .ovp .copyrow button{font-size:11.5px}
  .copyrow .ico{display:none}
}
#compareBtn{color:var(--text);font-weight:500}
#compareBtn:hover{background:var(--tint);color:var(--accent)}
#newWindowBtn{height:34px;gap:6px;padding:0 12px 0 10px;border:0;border-radius:9px;margin-left:6px;
  background:var(--field);color:var(--fg)}
#newWindowBtn .ico{width:16px;height:16px;stroke-width:1.9}
#newWindowBtn:hover{background:var(--active)}
#newWindowBtn:active{background:var(--edge)}
@media(max-width:1160px){#wsbtn span,#sharebtn span{display:none}}
@media(max-width:960px){#compareBtn span{display:none}}
@media(max-width:760px){
  .viewing .actions:has(#wsbtn:not([hidden])){display:flex;padding:0;border:0}
  .viewing .actions button:not(#wsbtn,#compareBtn,#newWindowBtn){display:none}
  .actions #compareBtn,.actions #wsbtn,.actions #sharebtn{padding:0 7px}
  #newWindowBtn{padding-inline:8px;gap:4px;margin-left:3px}
}
/* The file sidebar is resizable. Budget space using the actual toolbar width. */
header:has(#newWindowBtn:not([hidden])){container:desktopBar / inline-size}
@container desktopBar (max-width:1230px){
  #wsbtn span,#sharebtn span{display:none}
}
@container desktopBar (max-width:1080px){
  .btns button .caption{display:none}
}
@container desktopBar (max-width:900px){
  #compareBtn span{display:none}
  .actions :is(#compareBtn,#wsbtn,#sharebtn){padding-inline:6px}
}
@container desktopBar (max-width:810px){
  .top{gap:5px}
  .actions{gap:0}
  .actions button[data-tip="keysTitle"]{display:none}
  .actions :is(#wsbtn,#compareBtn,#sharebtn){width:30px}
  .btns{column-gap:1px}
}
@media(min-width:561px){
  @container desktopBar (max-width:760px){
    .search{width:clamp(104px,100cqi - 464px,210px)}
    .search kbd{display:none}
  }
}
</style></head><body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <defs><linearGradient id="folderBlue" x2="0" y2="1"><stop stop-color="#8cd7ff"/><stop offset="1" stop-color="#50aff7"/></linearGradient></defs>
</svg>
<div id="scrim" onclick="setSidebar(false)"></div>
<aside id="sidebar">
  <div class="side-head">
    <a href="#" class="brand" title="__BRAND__">
      __LOGO__<span class="trunc">__BRAND__</span>
    </a>
    <button class="square" data-icon="sidebar" data-tip="hideSide" onclick="setSidebar(false)"></button>
  </div>
  <div class="side-scroll">
    <h2 data-t="inFolder"></h2>
    <nav id="scope">
      <button data-scope="all" data-icon="files"><span data-t="allFiles"></span></button>
      <button data-scope="image" data-icon="image"><span data-t="onlyImages"></span></button>
      <button data-scope="slide" data-icon="slides"><span data-t="slides"></span></button>
      <button data-scope="ol" data-icon="pen"><span data-t="annotated"></span></button>
      <button data-scope="ov" data-icon="layers"><span>GeoJSON</span></button>
    </nav>
    <nav id="recent" hidden></nav>
  </div>
  <div class="host" title="__HOST__"><i data-icon="server"></i><span class="trunc">__HOST__</span></div>
</aside>
<div id="galleryResize" class="divider" role="separator" aria-orientation="vertical" aria-controls="sidebar" tabindex="0"></div>
<header>
  <div class="top">
    <button class="square" data-icon="sidebar" data-tip="showSide" id="showSide" onclick="setSidebar(true)"></button>
    <button class="square" id="parent" data-icon="up" data-tip="up" onclick="openDir(parentDir())"></button>
    <nav class="crumbs" id="crumbs"></nav>
    <button class="square" id="goFolder" data-tip="goFolder" data-icon="files" onclick="goToFolder()" hidden></button>
  </div>
  <label class="search" data-icon="search"><input id="filter" data-ph="filter" type="search" autocomplete="off"><kbd>/</kbd></label>
  <div class="btns" id="btns">
    <button class="square" data-tip="back" data-icon="back" onclick="back()"></button>
    <span class="vline"></span>
    <div class="fileinfo"><div class="trunc"><span id="title" class="trunc"></span><span id="dims" class="trunc"></span></div></div>
    <div class="pager">
      <button class="square" data-tip="prev" data-icon="left" onclick="step(-1)"></button>
      <span id="index"></span>
      <button class="square" data-tip="next" data-icon="right" onclick="step(1)"></button>
    </div>
    <span class="vline"></span>
    <button data-tip="adjtip" data-icon="sliders" id="adjbtn" onclick="adjPanel()" aria-controls="adjp"><span class="caption" data-t="adjust"></span></button>
    <button data-tip="drawtip" data-icon="pen" id="drawbtn" onclick="edBar()" aria-controls="dbar"><span class="caption" data-t="annotate"></span><span id="anchip"></span></button>
    <button data-tip="ovtip" data-icon="layers" id="layerbtn" onclick="setPanel(!ovPanel)" aria-controls="ovp"><span class="caption" data-t="overlays"></span><span id="ovchip" hidden></span></button>
    <button class="square" data-tip="full" data-icon="full" id="fullbtn" onclick="toggleFull()"></button>
  </div>
  <div class="actions">
    <button id="compareBtn" data-icon="compare" data-tip="compareTip" onclick="openComparison(event.shiftKey && current ? join(dir,current) : dir)" hidden><span data-t="compare"></span></button>
    <button id="sharebtn" data-icon="link" data-tip="sharetip" onclick="shareActiveWorkspace()" hidden><span data-t="sharebtn"></span></button>
    <button id="wsbtn" data-icon="switcher" data-tip="wstip" onclick="openWorkspaceSwitcher()" hidden><span data-t="wsbtn"></span></button>
    <button class="square" data-tip="keysTitle" data-icon="keyboard" onclick="$('help').showModal()"></button>
    <button class="square" id="theme" onclick="setTheme(!document.documentElement.classList.contains('dark'))"></button>
    <button id="newWindowBtn" data-icon="plus" hidden><span data-t="newWindow"></span></button>
  </div>
</header>
<main id="browser">
  <div class="tools">
    <h1 id="heading" data-t="allFiles"></h1>
    <button class="square" id="refresh" data-icon="refresh" data-tip="refresh" onclick="route()"></button>
    <label class="control" data-icon="sort">
      <span id="orderLabel"></span><i data-icon="down"></i>
      <select id="order" data-tip="sort">
        <option value="name" data-t="nameAsc"></option><option value="desc" data-t="nameDesc"></option>
        <option value="large" data-t="large"></option><option value="small" data-t="small"></option>
      </select>
    </label>
    <div class="switch">
      <button class="square" data-icon="grid" data-tip="gridView" id="gridView" onclick="layout(false)"></button>
      <button class="square" data-icon="list" data-tip="listView" id="listView" onclick="layout(true)"></button>
    </div>
  </div>
  <div id="grid"></div>
</main>
<div id="viewer"><div id="osd"></div><svg id="edit"></svg><svg id="sel"></svg>
  <div id="viewerState" role="status" hidden></div>
</div>
<div class="hud" id="hud">
  <span id="scale" hidden><span id="scalebar"></span><span id="scaletext"></span></span>
  <button id="xfchip" data-tip="xftip" onclick="xfChip(event)" hidden></button>
  <div class="dock">
    <button class="square" data-tip="minus" data-icon="minus" onclick="zoomBy(1/1.4)"></button>
    <button id="zoom" data-tip="actual" onclick="zoomBy(0)"></button>
    <button class="square" data-tip="plus" data-icon="plus" onclick="zoomBy(1.4)"></button>
    <span class="vline"></span>
    <button class="square" data-tip="fit" data-icon="fit" onclick="fitHome()"></button>
    <button class="square" data-tip="rottip" data-icon="rotate" id="rotbtn" onclick="xfRotate(event.shiftKey?-90:90)"></button>
    <button class="square" data-tip="fliptip" data-icon="flip" id="flipbtn" onclick="xfFlip(event.shiftKey?'v':'h')"></button>
  </div>
</div>
<div class="dbar" id="dbar"><div class="drow">
  <button data-tool="" data-icon="cursor" data-tip="tselect"><span data-t="bselect"></span></button>
  <button data-tool="poly" data-icon="poly" data-tip="tpoly"><span data-t="bpoly"></span></button>
  <button data-tool="free" data-icon="wave" data-tip="tfree"><span data-t="bfree"></span></button>
  <span class="dsep"></span>
  <button data-tool="add" data-icon="add" data-tip="tadd"><span data-t="badd"></span></button>
  <button data-tool="sub" data-icon="sub" data-tip="tsub"><span data-t="bsub"></span></button>
  <button data-tool="split" data-icon="split" data-tip="tsplit"><span data-t="bsplit"></span></button>
  <button data-act="del" class="square" data-icon="trash" data-tip="tdel"></button>
  <span class="dsep"></span><span class="drow" id="dcls"></span>
  <button id="dadd" class="square" data-icon="plus" data-tip="addcls"></button><input id="dnew" data-ph="newcls" maxlength="60" autocomplete="off">
  <span class="dsep"></span>
  <span class="history"><button data-act="undo" class="square" data-icon="undo" data-tip="tundo"></button>
  <button data-act="redo" class="square" data-icon="redo" data-tip="tredo"></button>
  <button data-act="save" id="dsave" data-tip="tsave"></button>
  <button data-act="close" class="square" data-icon="close" data-tip="drawoff"></button></span></div>
  <div class="dhint" id="dhint"></div>
</div>
<div class="adjp" id="adjp"><div class="row"><strong data-t="adjust"></strong><span class="sp"></span>
<button class="square" data-icon="close" data-tip="close" onclick="adjPanel(false)"></button></div>
<label><span data-t="bright"></span><input type="range" id="adj-b" min="-100" max="100" step="1"><span class="v" id="adjv-b"></span></label>
<label><span data-t="contrast"></span><input type="range" id="adj-c" min="-100" max="100" step="1"><span class="v" id="adjv-c"></span></label>
<label><span>Gamma</span><input type="range" id="adj-g" min="-100" max="100" step="1"><span class="v" id="adjv-g"></span></label>
<label><span data-t="satur"></span><input type="range" id="adj-s" min="0" max="300" step="5"><span class="v" id="adjv-s"></span></label>
<div class="row"><button class="outline" onclick="adjAuto()" data-t="auto"></button><button class="outline" id="invbtn" onclick="adjInvert()" data-tip="invtip"><span data-t="invert"></span></button><span class="sp"></span><button onclick="adjSet(ADJ0)" data-t="reset"></button></div>
<div class="sep"></div>
<div class="row"><strong data-t="orient"></strong><span class="sp"></span><button id="xfreset" onclick="xfReset()" data-t="reset"></button></div>
<div class="row orient">
  <button class="outline" data-icon="rotate" onclick="xfRotate(-90)" data-tip="rotl">90°</button>
  <button class="outline" data-icon="rotate" onclick="xfRotate(90)" data-tip="rotr">90°</button>
  <button id="xf-fh" class="outline" data-icon="flip" onclick="xfFlip('h')" data-tip="fliph"><span data-t="fliphshort"></span></button>
  <button id="xf-fv" class="outline" data-icon="flip" onclick="xfFlip('v')" data-tip="flipv"><span data-t="flipvshort"></span></button>
</div>
<label><span data-t="angle"></span><input type="range" id="xf-r" min="-180" max="180" step="1"><span class="v" id="xfv-r"></span></label>
</div>
<div id="inspectorResize" class="divider" role="separator" aria-orientation="vertical" aria-controls="ovp" tabindex="0"></div>
<aside class="ovp" id="ovp">
<div class="ovh"><div class="tabs"><button data-tab="ov" data-icon="layers"><span data-t="overlays"></span></button>
<button data-tab="an" data-icon="pen"><span data-t="annotations"></span><span id="andirty"></span></button></div>
<button class="square" data-icon="close" data-tip="close" onclick="setPanel(false)"></button></div>
<div class="pane" id="pane-ov">
<div class="panel-scroll">
  <div class="panel-actions">
    <div class="pane-heading" id="ovSourceTitle" data-t="layers"></div><span id="ovSourceCount" class="count"></span>
    <span class="sp"></span>
    <button class="square" data-icon="files" data-tip="fromserver" onclick="ovPick()"></button>
    <button class="square" data-icon="upload" data-tip="fromlocal" onclick="$('ovfile').click()"></button>
    <input type="file" id="ovfile" accept=".geojson,.json,application/geo+json,application/json" multiple hidden>
  </div>
  <div id="ovfiles"></div>
  <section id="ovopts">
    <div class="panel-actions">
      <label class="toggle-row"><input type="checkbox" id="ovShow"><span data-t="show"></span></label>
      <span class="sp"></span>
      <button class="subtle" id="ovAdjust" aria-controls="ovSettings" aria-expanded="false" data-icon="sliders"><span data-t="style"></span></button>
    </div>
    <div id="ovSettings" class="ovo" hidden>
      <label><input type="checkbox" id="ovA"><span data-t="ann"></span></label><label><input type="checkbox" id="ovD"><span data-t="det"></span></label>
      <label><input type="checkbox" id="ovFA"><span data-t="fillann"></span></label><label><input type="checkbox" id="ovFD"><span data-t="filldet"></span></label>
      <label class="wide"><span data-t="opacity"></span><input type="range" id="ovOp" min="0.05" max="1" step="0.05"><output id="opValue" for="ovOp"></output></label>
      <label class="wide"><span data-t="fillop"></span><input type="range" id="ovFO" min="0" max="0.8" step="0.05"><output id="foValue" for="ovFO"></output></label>
    </div>
  </section>
  <section id="ovcls" class="ins-section">
    <div class="panel-actions"><div class="pane-heading" data-t="classes"></div><span class="count" id="ovclsn"></span>
      <span class="sp"></span><div class="ovtools" id="ovctools">
      <button data-act="all" data-t="all"></button><button data-act="none" data-t="nonecls"></button>
      <button data-act="inv" data-t="inv"></button><button class="square" data-icon="sort" data-act="sort"></button></div>
    </div>
    <input type="search" id="ovcf" data-ph="clsfilter" autocomplete="off">
    <div id="ovclasses" class="ovcl"></div><div class="err" role="status" id="ovLocateError" hidden></div>
  </section>
  <details id="ovrois" class="ins-section" style="display:none">
    <summary class="panel-actions"><span class="pane-heading" data-t="roilist"></span><span id="ovroisn" class="count"></span><span class="sp"></span><i data-icon="down"></i></summary>
    <div class="ovtools" id="ovroitools"><input type="search" id="ovrf" data-ph="roifilter" autocomplete="off">
      <button id="ovroisort" data-act="roisort"></button></div>
    <div id="ovroilist" class="ovcl"></div><div class="sub" id="ovroimsg"></div>
  </details>
</div>
<div id="ovsel" class="selection"></div>
</div>

<div class="pane" id="pane-an">
<div class="panel-scroll">
  <div class="panel-actions">
    <div class="pane-heading" data-t="andir"></div><span class="sp"></span>
    <button id="andirbtn" data-act="pickdir"></button>
  </div>
  <div class="file-line" id="an-folder">
    <i data-icon="files"></i><span class="trunc" id="andirpath"></span>
    <button id="anstatus" data-act="save"></button>
  </div>
  <div id="anerror" class="err" role="alert" hidden></div>
  <div class="antools" id="anconflictbar" style="display:none">
    <button class="pri" data-act="forcesave" data-t="overwrite"></button>
    <button data-act="reload" data-t="reloaddisk"></button>
  </div>
  <div class="antools">
    <label class="toggle-row"><input type="checkbox" id="anShow"><span data-t="anshow"></span></label>
    <label class="toggle-row"><input type="checkbox" id="anFill"><span data-t="anfill"></span></label>
    <span class="sp"></span>
    <button class="square" data-act="bar" data-icon="pen" data-tip="drawtip"></button>
    <button class="square" data-act="undo" data-icon="undo" data-tip="tundo"></button>
    <button class="square" data-act="redo" data-icon="redo" data-tip="tredo"></button>
  </div>
  <section class="ins-section" id="anClasses">
    <div class="panel-actions"><div class="pane-heading" data-t="ancls"></div><span id="anClassCount" class="count"></span>
      <span class="sp"></span><button class="square" id="newClassToggle" data-icon="plus" data-tip="addcls" aria-controls="newClassRow" aria-expanded="false"></button></div>
    <div class="antools" id="newClassRow" hidden><input id="annewcls" data-ph="newcls" maxlength="60" autocomplete="off"><button data-act="addcls2" data-t="addcls"></button></div>
    <div id="anclslist"></div>
  </section>
  <section class="ins-section" id="anObjects">
    <div class="panel-actions"><div class="pane-heading" data-t="annlist"></div><span id="ancount" class="count"></span><span class="sp"></span>
      <div class="ovtools"><button data-act="vall" data-t="all"></button><button data-act="vnone" data-t="nonecls"></button></div></div>
    <div id="anlist" class="ovcl"></div>
  </section>
  <div class="sub" id="anmsg"></div>
</div>
<div id="ansel" class="selection"></div>
</div>
</aside>
<div id="drop" data-t="dropzone"></div>
<dialog id="ovpick" aria-labelledby="picktitle">
  <div class="mh"><h2 data-t="picktitle" id="picktitle"></h2><span class="path" id="pkpath"></span>
    <button class="square" data-icon="close" data-tip="close" onclick="pickClose()"></button></div>
  <div class="pk" id="pklist"></div>
</dialog>
<dialog id="help" aria-labelledby="helpTitle">
  <div class="mh"><h2 data-t="keysTitle" id="helpTitle"></h2><span class="sp"></span>
    <button class="square" data-icon="close" data-tip="close" onclick="$('help').close()"></button></div>
  <div id="shortcuts"></div>
</dialog>
<dialog id="dirpick" aria-labelledby="dpkTitle">
  <div class="mh"><h2 id="dpkTitle" data-t="andirtitle"></h2><span class="path" id="dpkpath"></span>
    <button class="square" data-icon="close" data-tip="close" onclick="dirPickClose()"></button></div>
  <div class="setup">
    <div id="dpksug" class="row"></div>
    <div class="row"><input id="dpkmk" data-ph="andirmkph" autocomplete="off">
      <button class="outline" onclick="dirPickMk()" data-t="andirmk"></button>
      <button class="pri" onclick="dirPickUse()" data-t="andiruse"></button></div>
  </div>
  <div class="pk" id="dpklist"></div>
</dialog>
<script>
const START = __START__, CONF = __CONF__;      // CONF: annotations folder, project classes, root
const viewWindow = !CONF.locked && window.parent !== window && new URLSearchParams(location.search).get("w");
const desktopView = /^[0-9a-f]{32}$/.test(viewWindow);
function viewFetch(url, options = {}) {
  if (!desktopView) return fetch(url, options);
  return fetch(url, {...options, headers:{...options.headers, "X-Peek-View":viewWindow}});
}
// Share the workspace language across short-lived local viewer ports.
const uiLanguage = document.cookie.match(/(?:^|; *)peek_lang=(zh|en)(?:;|$)/)?.[1];
const ZH = (uiLanguage || navigator.language || "").toLowerCase().startsWith("zh");
const T = ZH ? {
  allFiles:"全部文件", inFolder:"当前目录", onlyImages:"普通图片", slides:"数字切片", images:"图片", folders:"文件夹", recent:"最近打开",
  sort:"排序方式", nameAsc:"名称升序", nameDesc:"名称降序", large:"从大到小", small:"从小到大", refresh:"刷新目录",
  gridView:"网格视图", listView:"列表视图", dark:"切换到深色外观", light:"切换到浅色外观", hideSide:"收起侧栏", showSide:"展开侧栏",
  noMatch:"没有符合条件的文件", clear:"清除筛选", retry:"重试", close:"关闭", noViewer:"看图组件未加载，请检查网络连接后重试。",
  minus:"缩小 (−)", plus:"放大 (+)", actual:"原始大小 (100%)", annotate:"标注", keysTitle:"键盘快捷键", exit:"退出全屏 (f)",
  search:"搜索文件", navigate:"浏览", switchImage:"切换图片", view:"查看图片", home:"适应窗口", fullscreen:"全屏", rotating:"旋转 90°",
  flipping:"水平 / 垂直翻转", tools:"标注工具", visibility:"显示或隐藏", finish:"完成多边形", undo:"撤销",
  savelbl:"保存", annotated:"已标注",
  root:"根目录", empty:"这里没有图片或子文件夹", folder:"文件夹", slide:"切片 · ", loading:"载入中…", levels:" 层",
  zoom:"缩放", newtab:"⌘+点击：在新标签页打开", filter:"筛选文件名…", back:"返回文件夹 (Esc)", prev:"上一张 (←)", next:"下一张 (→)",
  fit:"适应窗口 (0)", full:"全屏 (f)",
  ovtip:"参考层 GeoJSON (o)", overlays:"参考层", fromserver:"工作区文件", fromlocal:"本机文件",
  dropzone:"松开，作为只读参考层叠到图上",
  none:"还没有参考叠加层", ann:"区域", det:"检测 / 细胞", fillann:"填充区域", filldet:"填充检测", show:"显示参考层",
  opacity:"不透明度", classes:"分类", unclassified:"未分类", objects:" 个对象", notloaded:"未载入", load:"载入", remove:"移除",
  queued:"排队中…", uploading:"上传中", reading:"读取文件…", parsing:"解析 JSON…", indexing:"建立索引", layers:"来源", style:"样式", details:"详情", source:"文件", kind:"类型", label:"原始名称", category:"分类", readOnly:"只读", area:"面积", score:"得分", region:"区域", clearSel:"取消选择",
  picktitle:"选择服务器上的参考 GeoJSON", pickempty:"这里没有 .geojson / .json 文件", up:"上一级", uploadfail:"上传失败",
  keys:"r/⇧R 旋转 · x/y 翻转 · i 反色 · e 标注工具条 · 1–9 分类 · ⌘Z/⇧⌘Z 撤销重做 · h 参考层 · v 标注层 · Esc 返回",
  types:{annotation:"区域", detection:"检测", cell:"细胞", tile:"图块", tma:"TMA 芯"},
  clsfilter:"筛选分类…", all:"全选", nonecls:"全不选", inv:"反选", byname:"名称", bycount:"数量",
  locate:"定位", locateNext:"定位下一个 · Shift 点按上一个", locateError:"无法定位此标注，请重试。", visibility:"显示或隐藏",
  roilist:"区域排行", roifilter:"筛选标签 / 模型…", byscore:"得分", byarea:"面积",
  roitoomany:"对象过多，请直接在切片上点击查看", roicapped:"仅列出前 500 个高优区域",
  copytoan:"复制到标注",
  drawtip:"工作标注工具条 (e)", drawoff:"关闭工具条 (e)", openbar:"✎ 工具条 (e)",
  bselect:"选择", bpoly:"多边形", bfree:"手绘", badd:"加上", bsub:"挖掉", bsplit:"分割",
  tselect:"选择标注 (m)", tpoly:"画新标注：逐点点击，双击结束；拖动仍是平移 (p)", tfree:"画新标注：按住拖动，松开自动保存 (l)",
  tadd:"加上：画一块并进选中的标注", tsub:"挖掉：从选中的标注里去掉画出的区域", tsplit:"分割：画一条完整穿过选中标注的线",
  tdel:"删除选中的标注 (Delete)", addcls:"新增分类", newcls:"新分类名，回车", tundo:"撤销 (⌘Z)", tredo:"重做 (⇧⌘Z)",
  tsave:"自动保存状态（点击或按 ⌘S 立即同步）",
  dnosel:"先选中一个工作标注（↖ 选择）",
  annotations:"标注",
  andir:"标注目录", andirnone:"未选择目录", andirpick:"选择目录…", andirchange:"更换",
  andirlocked:"标注目录", viewonlyshare:"仅查看",
  andirtitle:"选择标注保存目录", andiruse:"✓ 使用当前目录", andirmk:"+ 新建子目录", andirmkph:"新文件夹名，回车", andirrec:"推荐：",
  autosaved:"✓ 已自动保存", autosaving:"● 自动保存中…", nofileyet:"尚未勾画（画完自动保存）",
  saveerr:"⚠ 保存失败（点击重试）", anconflict:"⚠ 磁盘文件已被外部修改", overwrite:"覆盖磁盘", reloaddisk:"重新载入",
  anshow:"显示", anfill:"填充", anundo:"↶ 撤销", anredo:"↷ 重做", ancls:"分类", delcls:"移除此分类",
  annlist:"标注", annone:"这张切片还没有工作标注", unsaved:"还有尚未写入磁盘的标注修改，确定离开吗？",
  splitmiss:"这条线没有把标注分成两块，需要完整穿过它。", emptyres:"挖完后区域为空，标注已删除（可 ⌘Z 撤销）。",
  needlib:"几何编辑库未载入（需要访问 cdn.jsdelivr.net）",
  clskeys:"点击或按 1–9：设为当前画笔分类；若已选中工作标注则直接改其分类并自动保存",
  rohint:"参考层为只读，按 1–9 只切换画笔分类，不会改动参考文件",
  fillop:"填充浓度", adjtip:"图像显示 / 旋转翻转 (b)", adjust:"图像显示", bright:"亮度", contrast:"对比度", satur:"饱和度",
  auto:"自动", reset:"重置", invert:"反色", invtip:"反色显示 (i)", orient:"旋转与翻转", angle:"角度",
  rottip:"顺时针旋转 90° (r) · Shift+点击：逆时针 90° (⇧R)", fliptip:"左右翻转 (x) · Shift+点击：上下翻转 (y)",
  rotl:"逆时针旋转 90° (⇧R)", rotr:"顺时针旋转 90° (r)", fliph:"左右翻转 (x)", flipv:"上下翻转 (y)",
  fliphshort:"左右", flipvshort:"上下", xftip:"图像方向 · 点击打开面板，⌥+点击复位 (⇧0)",
  goFolder:"前往文件夹 (⌘/Ctrl L)", resize:"拖动调整宽度，双击还原",
  wsbtn:"切换工作区", wstip:"切换服务器或切片文件夹",
  newWindow:"新建窗口", compare:"对比", compareTip:"在并排窗口选择切片 · 按住 Shift 点击可打开当前切片",
  openBeside:"按住 ⌘ 或 Ctrl 点击，在并排窗口打开",
  sharebtn:"共享", sharetip:"共享当前工作区", shareUnsaved:"请先保存标注，再共享工作区。",
}
 : {
  allFiles:"All files", inFolder:"Current folder", onlyImages:"Images", slides:"Whole slides", images:"Images", folders:"Folders", recent:"Recently opened",
  sort:"Sort by", nameAsc:"Name A–Z", nameDesc:"Name Z–A", large:"Largest first", small:"Smallest first", refresh:"Refresh folder",
  gridView:"Grid view", listView:"List view", dark:"Switch to dark mode", light:"Switch to light mode", hideSide:"Hide sidebar", showSide:"Show sidebar",
  noMatch:"No matching files", clear:"Clear filters", retry:"Try again", close:"Close", noViewer:"The viewer could not load. Check your connection and try again.",
  minus:"Zoom out (−)", plus:"Zoom in (+)", actual:"Actual size (100%)", annotate:"Annotate", keysTitle:"Keyboard shortcuts", exit:"Exit full screen (f)",
  search:"Search files", navigate:"Browse", switchImage:"Switch image", view:"Image viewer", home:"Fit to window", fullscreen:"Full screen", rotating:"Rotate 90°",
  flipping:"Flip H / V", tools:"Drawing tools", visibility:"Toggle visibility", finish:"Finish polygon", undo:"Undo",
  savelbl:"Save", annotated:"Annotated",
  root:"Home", empty:"No images or folders here", folder:"Folder", slide:"Slide · ", loading:"Loading…", levels:" levels",
  zoom:"Zoom", newtab:"⌘-click: open in a new tab", filter:"Filter by name…", back:"Back to folder (Esc)", prev:"Previous (←)",
  next:"Next (→)", fit:"Fit to window (0)", full:"Full screen (f)",
  ovtip:"Reference GeoJSON overlays (o)", overlays:"Overlays", fromserver:"Workspace", fromlocal:"This computer",
  dropzone:"Drop to add as a read-only reference overlay",
  none:"No reference overlays", ann:"Regions", det:"Detections / cells", fillann:"Fill regions", filldet:"Fill detections",
  show:"Show overlays", opacity:"Opacity", classes:"Classes", unclassified:"Unclassified", objects:" objects",
  notloaded:"not loaded", load:"Load", remove:"Remove", queued:"waiting…", uploading:"uploading", reading:"reading…",
  parsing:"parsing JSON…", indexing:"indexing", layers:"Sources", style:"Style", details:"Details", source:"File", kind:"Type", label:"Original name", category:"Class", readOnly:"Read only", area:"Area", score:"Score", region:"Region", clearSel:"Clear selection", picktitle:"Choose a reference GeoJSON on the server",
  pickempty:"No .geojson or .json files here", up:"Up", uploadfail:"Upload failed",
  keys:"r/⇧R rotate · x/y flip · i invert · e toolbar · 1–9 class · ⌘Z/⇧⌘Z undo/redo · h overlays · v annotations · Esc back",
  types:{annotation:"region", detection:"detection", cell:"cell", tile:"tile", tma:"TMA core"},
  clsfilter:"Filter classes…", all:"All", nonecls:"None", inv:"Invert", byname:"name", bycount:"count",
  locate:"Locate", locateNext:"Locate next · Shift-click for previous", locateError:"Could not locate this object. Try again.", visibility:"Show or hide",
  roilist:"Ranked regions", roifilter:"Filter label / layer…", byscore:"score", byarea:"area",
  roitoomany:"Too many objects to list — click directly on the slide", roicapped:"Showing top 500 regions",
  copytoan:"Copy to annotations",
  drawtip:"Working annotation toolbar (e)", drawoff:"Close the toolbar (e)", openbar:"✎ Toolbar (e)",
  bselect:"Select", bpoly:"Polygon", bfree:"Freehand", badd:"Add", bsub:"Cut out", bsplit:"Split",
  tselect:"Select an annotation (m)", tpoly:"New annotation: click point by point, double-click to finish; dragging still pans (p)",
  tfree:"New annotation: drag to draw, release to finish & auto-save (l)",
  tadd:"Add: draw an area to merge into the selected annotation", tsub:"Cut out: remove the drawn area from the selected annotation",
  tsplit:"Split: draw a line right across the selected annotation", tdel:"Delete the selected annotation (Delete)",
  addcls:"Add a class", newcls:"New class name, Enter", tundo:"Undo (⌘Z)", tredo:"Redo (⇧⌘Z)",
  tsave:"Auto-save status (click or ⌘S to flush immediately)",
  dnosel:"Select a working annotation first (↖ Select)",
  annotations:"Annotations",
  andir:"Folder", andirnone:"No folder selected", andirpick:"Set folder…", andirchange:"Change",
  andirlocked:"Annotations", viewonlyshare:"View only",
  andirtitle:"Choose annotations folder", andiruse:"✓ Use this folder", andirmk:"+ New folder", andirmkph:"Folder name, Enter", andirrec:"Suggested: ",
  autosaved:"✓ Auto-saved", autosaving:"● Saving…", nofileyet:"Not outlined yet (auto-saves as you draw)",
  saveerr:"⚠ Save failed (click to retry)", anconflict:"⚠ File changed externally on disk", overwrite:"Overwrite", reloaddisk:"Reload",
  anshow:"Show", anfill:"Fill", anundo:"↶ Undo", anredo:"↷ Redo", ancls:"Classes", delcls:"Remove class",
  annlist:"Annotations", annone:"No working annotations on this slide yet", unsaved:"Annotation changes have not been saved to disk yet. Leave anyway?",
  splitmiss:"The line did not cut the annotation in two; it has to go right across.", emptyres:"Nothing was left, so the annotation was deleted (⌘Z brings it back).",
  needlib:"The geometry library did not load (needs cdn.jsdelivr.net)",
  clskeys:"Click or press 1–9: sets brush class, and relabels any selected working annotation (auto-saved)",
  rohint:"Reference layers are read-only; keys 1–9 only switch the drawing brush",
  fillop:"Fill strength", adjtip:"Display / rotate & flip (b)", adjust:"Display", bright:"Brightness", contrast:"Contrast",
  satur:"Saturation", auto:"Auto", reset:"Reset", invert:"Invert", invtip:"Invert image colors (i)", orient:"Rotate & flip", angle:"Angle",
  rottip:"Rotate 90° clockwise (r) · Shift-click: 90° counter-clockwise (⇧R)", fliptip:"Flip horizontally (x) · Shift-click: flip vertically (y)",
  rotl:"Rotate 90° counter-clockwise (⇧R)", rotr:"Rotate 90° clockwise (r)", fliph:"Flip horizontally (x)", flipv:"Flip vertically (y)",
  fliphshort:"Flip H", flipvshort:"Flip V", xftip:"Orientation · click for panel, ⌥-click to reset (⇧0)",
  goFolder:"Go to folder (⌘/Ctrl L)", resize:"Drag to resize, double-click to reset",
  wsbtn:"Workspaces", wstip:"Switch server or slides folder",
  newWindow:"New Window", compare:"Compare", compareTip:"Choose a slide side by side · Shift-click to open the current slide",
  openBeside:"⌘ or Ctrl-click to open side by side",
  sharebtn:"Share", sharetip:"Share this workspace", shareUnsaved:"Save your annotations before sharing.",
};
document.documentElement.lang = ZH ? "zh" : "en";
// Small, self-contained icons keep local and SSH launches identical.
const paths = {
  compare:"M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM12 4v16M6 8h3m6 0h3",
  lock:"M6 10h12a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2ZM8 10V7a4 4 0 1 1 8 0v3m-4 4v3",
  copy:"M10 8h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2ZM15 5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2",
  locate:"M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0ZM12 2v4m0 12v4M2 12h4m12 0h4M14 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z",
  switcher:"M3 7h16m-4-4 4 4-4 4M21 17H5m4 4-4-4 4-4",
  link:"M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71",
  sidebar:"M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm4 0v16",
  files:"M3 6a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM3 10h18",
  image:"M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM3 17l5-5 4 4 5-6 4 4M10 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z",
  slides:"M6 13V4a1 1 0 0 1 1-1h13a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1ZM3 8v9a1 1 0 0 0 1 1h13M16 8.5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z",
  layers:"m2 7 10-5 10 5-10 5ZM2 12l10 5 10-5M2 17l10 5 10-5",
  server:"M4 4h16a1.5 1.5 0 0 1 1.5 1.5v11A1.5 1.5 0 0 1 20 18H4a1.5 1.5 0 0 1-1.5-1.5v-11A1.5 1.5 0 0 1 4 4ZM8 21h8M12 18v3",
  up:"M5 11l7-7 7 7M12 4v16", back:"M11 5l-7 7 7 7M4 12h16", left:"m15 5-7 7 7 7",right:"m9 5 7 7-7 7",down:"m6 9 6 6 6-6",
  search:"M17.5 10.5a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM16 16l5 5",
  keyboard:"M4 5h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM6 9h.1M10 9h.1M14 9h.1M18 9h.1M6 12h.1M10 12h.1M14 12h.1M18 12h.1M9 15h6",
  moon:"M21 13.5A9 9 0 0 1 10.5 3 9 9 0 1 0 21 13.5Z",
  sun:"M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0ZM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M5 19l1.5-1.5M17.5 6.5 19 5",
  refresh:"M20 10A8 8 0 1 0 19 17M20 4v6h-6",
  sort:"M4 6h10M4 11h7M4 16h4M18 6v14m-4-4 4 4 4-4",
  grid:"M4 4h6v6H4ZM14 4h6v6h-6ZM4 14h6v6H4ZM14 14h6v6h-6Z",
  list:"M4 6h.5M4 12h.5M4 18h.5M9 6h12M9 12h12M9 18h12",
  sliders:"M3 6h3m4 0h11M3 12h11m4 0h3M3 18h5m4 0h9M10 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM18 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM12 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z",
  pen:"m4 15-1 6 6-1L20 9a2.5 2.5 0 0 0 0-3.5L18.5 4A2.5 2.5 0 0 0 15 4ZM13 6l5 5",
  full:"M9 4H4v5M15 4h5v5M4 15v5h5M15 20h5v-5",exit:"M4 9h5V4M15 4v5h5M4 15h5v5M15 20v-5h5",
  fit:"M8 3H3v5M16 3h5v5M3 16v5h5M16 21h5v-5M7 8h10v8H7Z",
  rotate:"M20 10A8 8 0 1 0 19 17M20 4v6h-6M12 8v4l3 1.5",
  flip:"M12 3v2m0 3v2m0 4v2m0 3v2M8 5v14H2ZM16 5v14h6Z",
  minus:"M5 12h14",plus:"M5 12h14M12 5v14",close:"M6 6l12 12M18 6 6 18",
  cursor:"M4 3l5 17 3.5-7.5L20 9Z",poly:"M6 6l11 2-4 11-9-6ZM4 4h4v4H4ZM15 6h4v4h-4ZM11 17h4v4h-4Z",
  wave:"M3 15c5-13 9-12 7-4s-3 12 4 5 5 2 7-3",
  add:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM8 12h8M12 8v8",
  sub:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM8 12h8",
  split:"M9 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm0 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM8 8l12 12M8 16 20 4",
  trash:"M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7",
  undo:"M9 5 3 11l6 6M3 11h11q7 0 7 8",redo:"m15 5 6 6-6 6m6-6H10q-7 0-7 8",
  upload:"M5 10l7-7 7 7M12 3v13M3 15v5h18v-5",
  alert:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v6M12 17v.1"
};
const icon = key => `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[key]}"/></svg>`;
document.querySelectorAll("[data-icon]").forEach(el => el.insertAdjacentHTML("afterbegin", icon(el.dataset.icon)));
function label(el, value) { el.title = value; el.setAttribute("aria-label", value); }
function pressed(el, value) { el.classList.toggle("on", value); el.setAttribute("aria-pressed", String(value)); }
function slider(el, value) {
  el.value = value;
  el.style.setProperty("--progress", (el.valueAsNumber - el.min) / (el.max - el.min) * 100 + "%");
}
document.querySelectorAll("[data-tip]").forEach(b => label(b, T[b.dataset.tip]));
document.querySelectorAll("[data-ph]").forEach(i => { i.placeholder = T[i.dataset.ph]; i.setAttribute("aria-label", i.placeholder); });
document.querySelectorAll("[data-t]").forEach(e => e.textContent = T[e.dataset.t]);
let dir = "", entries = [], images = [], osd = null, current = null, mpp = null, curInfo = null;
const $ = id => document.getElementById(id);
const enc = encodeURIComponent;
const fmt = n => n >= 1e9 ? (n/1e9).toFixed(1)+" GB" : n >= 1e6 ? (n/1e6).toFixed(1)+" MB" : n >= 1e3 ? (n/1e3).toFixed(0)+" KB" : n+" B";
const join = (a, b) => a ? a + "/" + b : b;

const parentDir = () => dir.split("/").slice(0,-1).join("/");
let rootLabel = T.root, scope = "all", recent = [], scrollTop = 0;
function crumbs() {
  let path = "";
  const link = (name, rel) => `<a title="${esc(name)}" href="#${enc(rel)}">${esc(name)}</a>`;
  let html = link(rootLabel, "");
  for (const part of dir.split("/").filter(Boolean)) {
    path = join(path, part);
    html += icon("right") + link(part, path);
  }
  $("crumbs").innerHTML = html;
  $("crumbs").scrollLeft = $("crumbs").scrollWidth;
  $("parent").disabled = !dir;
}
if (window.parent !== window) {
  if (desktopView) {
    const button = $("newWindowBtn");
    button.hidden = false;
    button.title = T.newWindow + (/Mac/.test(navigator.platform) ? " (⌘N)" : " (Ctrl+N)");
    button.onclick = () => window.parent.postMessage({type:"peek-new-window"}, "*");
  }
  $("compareBtn").hidden = !desktopView;
  if (!CONF.locked) $("sharebtn").hidden = false;
  $("wsbtn").hidden = false;
  $("goFolder").hidden = false;
  try { window.parent.postMessage({ type: "peek-title", title: document.title }, "*"); } catch (_) {}
}
async function openComparison(path) {
  if (!desktopView || $("compareBtn").disabled) return;
  const source = document.referrer && new URL(document.referrer);
  if (!source || source.protocol !== "http:" || source.hostname !== "127.0.0.1") return;
  $("compareBtn").disabled = true;
  try {
    if (AN.dir && anPending()) await anFlushSave();
    window.parent.postMessage({type:"peek-compare", path}, source.origin);
  } finally {
    $("compareBtn").disabled = false;
  }
}
document.addEventListener("click", e => {
  if (!desktopView || !(e.ctrlKey || e.metaKey)) return;
  const link = e.target.closest("#grid a.card[href^='#'], #recent a[href^='#']");
  if (!link) return;
  e.preventDefault();
  openComparison(decodeURIComponent(link.hash.slice(1)));
}, true);
async function shareActiveWorkspace() {
  if (window.parent !== window && !CONF.locked) {
    if (anPending() && AN.dir) { try { await anFlushSave(); } catch (_) {} }
    if (anPending()) { alert(T.shareUnsaved); return; }
    // The annotation folder can change after launch. Only pass a path to
    // the local Hub origin, never through a wildcard postMessage.
    const parent = document.referrer && new URL(document.referrer);
    if (parent && parent.hostname === "127.0.0.1" && parent.protocol === "http:") {
      window.parent.postMessage({type:"peek-share-active", ann:AN.dir || ""}, parent.origin);
    } else window.parent.postMessage({type:"peek-share-active"}, "*");
  }
}
async function goToFolder(path = "") {
  if (window.parent !== window && await prepareToLeave()) {
    window.parent.postMessage({type:"peek-go-folder", path}, "*");
  }
}
async function prepareToLeave() {
  if (anPending() && AN.dir) { try { await anFlushSave(); } catch (_) {} }
  return !anPending() || confirm(T.unsaved);
}
window.addEventListener("message", async e => {
  if (window.parent === window || e.source !== window.parent || !e.data) return;
  if (e.data.type === "peek-set-theme") setTheme(!!e.data.dark);
  if (e.data.type === "peek-prepare") {
    const ok = await prepareToLeave();
    window.parent.postMessage({type:"peek-prepared", action:e.data.action, ok}, e.origin);
  }
});
async function openWorkspaceSwitcher() {
  if (window.parent !== window && await prepareToLeave()) {
    window.parent.postMessage({ type: "peek-open-switcher" }, "*");
  }
}
function esc(s){return String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}

function setTheme(dark) {
  document.documentElement.classList.toggle("dark", dark);
  $("theme").innerHTML = icon(dark ? "sun" : "moon");
  label($("theme"), dark ? T.light : T.dark);
  PREFS.dark = dark; prefsSave();
}
const compact = matchMedia("(max-width:960px)");
function setSidebar(open) {
  document.body.classList.toggle("collapsed", !open);
  if (!compact.matches) { PREFS.collapsed = !open; prefsSave(); }
}
compact.addEventListener("change", () => {
  setSidebar(!compact.matches && !PREFS.collapsed);
  if (compact.matches && ovPanel) adjPanel(false);
});
function layout(list) {
  $("grid").classList.toggle("list", list);
  pressed($("gridView"), !list); pressed($("listView"), list);
  PREFS.list = list; prefsSave();
}
function updateOrder() {
  const order = $("order");
  $("orderLabel").textContent = order.selectedOptions[0].textContent;
  PREFS.order = order.value; prefsSave();
}
$("order").addEventListener("change", () => { updateOrder(); render(); });
$("scope").addEventListener("click", e => {
  const button = e.target.closest("[data-scope]");
  if (!button || listed === null) return;
  scope = button.dataset.scope;
  if (compact.matches) setSidebar(false);
  render(); window.scrollTo(0,0);
});
function clearFilters() {
  scope = "all"; $("filter").value = ""; render();
}
function remember(path) {
  recent = [path, ...recent.filter(p => p !== path)].slice(0,8);
  store(sessionStorage, "peek.recent", recent);
}
function renderRecent() {
  $("recent").hidden = !recent.length;
  $("recent").innerHTML = `<h2>${T.recent}</h2>` + recent.map(p =>
    `<a href="#${enc(p)}" title="${esc(p)}">${icon("image")}<span class="trunc">${esc(p.split("/").pop())}</span></a>`).join("");
}
// Remember intentional sizes across viewer ports. A small window temporarily
// clamps the panel but must not overwrite the user's preferred width.
function resizePanel(id, property, right = false) {
  const handle = $(id), panel = $(handle.getAttribute("aria-controls"));
  const edge = right ? -1 : 1;
  const minimum = right ? 268 : 172;
  let preferred = Number(PREFS[id]) || 0, drag = null;
  label(handle, T.resize);
  const limit = () => right
    ? Math.min(640, innerWidth <= 760 ? innerWidth * .92 : innerWidth - 436)
    : Math.min(440, innerWidth - (compact.matches ? 46 : 560));
  function apply() {
    const max = Math.floor(limit()), min = Math.min(minimum, max);
    if (preferred) document.body.style.setProperty(property, Math.min(max, Math.max(min, preferred)) + "px");
    else document.body.style.removeProperty(property);
    handle.setAttribute("aria-valuemin", min);
    handle.setAttribute("aria-valuemax", max);
    handle.setAttribute("aria-valuenow", Math.round(parseFloat(getComputedStyle(panel).width)));
  }
  function set(px) {
    preferred = px == null ? 0 : Math.min(Math.floor(limit()), Math.max(minimum, Math.round(px)));
    apply();
  }
  function save() { PREFS[id] = preferred; prefsSave(); }
  handle.onpointerdown = e => {
    if (e.button !== 0 || drag) return;
    drag = {id:e.pointerId, start:e.clientX, width:panel.getBoundingClientRect().width};
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("dragging");
    document.body.classList.add("resizing");
  };
  handle.onpointermove = e => {
    if (e.pointerId === drag?.id) set(drag.width + edge * (e.clientX - drag.start));
  };
  handle.onlostpointercapture = e => {
    if (e.pointerId !== drag?.id) return;
    drag = null;
    handle.classList.remove("dragging");
    document.body.classList.remove("resizing");
    save();
  };
  handle.ondblclick = () => { set(null); save(); };
  handle.onkeydown = e => {
    if (e.key === "Enter") set(null);
    else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      const step = e.shiftKey ? 32 : 8;
      set(panel.getBoundingClientRect().width + edge * (e.key === "ArrowRight" ? step : -step));
    } else return;
    e.preventDefault(); e.stopPropagation(); save();
  };
  addEventListener("resize", apply);
  apply();
}
function initBrowser() {
  resizePanel("galleryResize", "--rail");
  resizePanel("inspectorResize", "--side", true);
  setTheme(!!PREFS.dark);
  layout(!!PREFS.list);
  setSidebar(!compact.matches && !PREFS.collapsed);
  if (Array.from($("order").options).some(o => o.value === PREFS.order)) $("order").value = PREFS.order;
  updateOrder();
  recent = store(sessionStorage, "peek.recent") || [];
  renderRecent();
  const groups = [
    [T.navigate, [T.search, "/"], [T.switchImage, "←", "→"], [T.back.split(" (")[0], "Esc"], [T.keysTitle, "?"]],
    [T.view, [T.zoom, "−", "+"], [T.home, "0"], [T.fullscreen, "F"], [T.rotating, "R", "⇧ R"], [T.flipping, "X", "Y"], [T.adjust, "B"], [T.invert, "I"]],
    [T.overlays, [T.overlays, "O"], [T.visibility, "H"], [T.ann, "A"], [T.det, "D"], [T.filldet, "⇧ F"]],
    [T.annotate, [T.tools, "E"], [T.bselect, "M"], [T.bpoly, "P"], [T.bfree, "L"], [T.finish, "Enter"], [T.undo, "⌘/Ctrl Z"], [T.savelbl, "⌘/Ctrl S"]]
  ];
  $("shortcuts").innerHTML = groups.map(([group, ...rows]) => `<div><h3>${group}</h3>` +
    rows.map(([name, ...keys]) => `<p>${name}${keys.map(k => `<kbd>${k}</kbd>`).join("")}</p>`).join("") + "</div>").join("");
  // Give direct image launches their own URL so that "#" always leads back to the root.
  if (START && !location.href.includes("#")) history.replaceState(null, "", "#" + enc(START));
  history.scrollRestoration = "manual";
  $("grid").innerHTML = `<div class="empty">${T.loading}</div>`;
}

// Refresh even on a return to the same folder (a newly saved GeoJSON can change the badges).
let listed = null, requestId = 0;
async function readJSON(url) {
  const r = await viewFetch(url);
  if (!r.ok && !(r.headers.get("Content-Type") || "").includes("json")) throw new Error(await r.text() || r.statusText);
  const data = await r.json();
  if (data.error) throw new Error(data.error);
  return data;
}
async function route() {
  const id = ++requestId;
  if (anPending() && location.hash !== AN.hash) {
    if (AN.dir) await anFlushSave();
    if (id !== requestId) return;
    if (anPending() && !confirm(T.unsaved)) { history.replaceState(null, "", AN.hash || location.pathname); return; }
    anResetSlide();
  }
  if (compact.matches) setSidebar(false);
  let d;
  try {
    d = await readJSON("/api/list?p=" + enc(decodeURIComponent(location.hash.slice(1))));
  } catch (err) {
    if (id !== requestId) return;
    listed = null;
    showBrowser(); crumbs();
    $("grid").innerHTML = `<div class="empty err">${icon("alert")}${esc(err.message)}
      <button class="outline" onclick="route()">${T.retry}</button><a href="#">${T.root}</a></div>`;
    return;
  }
  if (id !== requestId) return;
  if (listed !== d.path) {
    $("filter").value = ""; scope = "all"; scrollTop = 0;
  } else if (!current) scrollTop = window.scrollY;
  if (window.parent !== window) window.parent.postMessage({type:"peek-title", title:d.open ? "Peek · " + d.open : document.title}, "*");
  listed = dir = d.path;
  rootLabel = d.root.split(/[\\/]/).filter(Boolean).pop() || T.root;
  entries = d.entries;
  if (d.open) {
    images = matching().filter(e => e.type !== "dir");
    // History, recent files and new tabs may point outside the active filter.
    if (!images.some(e => e.name === d.open)) images = entries.filter(e => e.type !== "dir").sort(byOrder);
    showImage(d.open, id);
    return;
  }
  showBrowser(); crumbs(); renderRecent(); render();
  window.scrollTo(0, scrollTop);
}
function openDir(path) { location.hash = "#" + enc(path); }
function openImage(name) { location.hash = "#" + enc(join(dir, name)); }
window.addEventListener("hashchange", route);
function byOrder(a, b) {
  const key = PREFS.order;
  if (a.type !== b.type && (a.type === "dir" || b.type === "dir")) return a.type === "dir" ? -1 : 1;
  if (key === "desc") return natural(b.name, a.name);
  if (a.size !== b.size && (key === "large" || key === "small")) return (a.size - b.size) * (key === "large" ? -1 : 1);
  return natural(a.name, b.name);
}
function matching() {
  const q = $("filter").value.trim().toLowerCase();
  return entries.filter(e => (!q || e.name.toLowerCase().includes(q)) &&
    (scope === "all" || (scope === "ov" ? e.ov : scope === "ol" ? e.ol : e.type === scope))).sort(byOrder);
}
const folderArt = `<svg class="folder-art" viewBox="0 0 40 34" aria-hidden="true">
  <path fill="#459eea" d="M2 7a4 4 0 0 1 4-4h9q2 0 3 1.5L20 7h14a4 4 0 0 1 4 4v15H2Z"/>
  <rect fill="#d4edff" x="4" y="9" width="32" height="16" rx="2"/>
  <path fill="url(#folderBlue)" d="M1.5 14q0-3 3-3h31q3 0 3 3l-1 14q-.2 3-3.5 3H6q-3.3 0-3.5-3Z"/>
</svg>`;
function card(e) {
  const name = esc(e.name), p = enc(join(dir, e.name));
  if (e.type === "dir") return `<a class="card folder" href="#${p}" title="${name}">${folderArt}
    <span class="name">${name}</span>${icon("right")}</a>`;
  const ext = name.split(".").pop().toUpperCase();
  const geo = e.ol ? `<span class="tag">${icon("pen")}${T.annotated}</span>` : e.ov ? `<span class="tag">${icon("layers")}GeoJSON</span>` : "";
  return `<a class="card file" href="#${p}" title="${e.type === "slide" ? T.slide : ""}${name}${desktopView ? " · " + T.openBeside : window.parent === window ? " · " + T.newtab : ""}">
    <div class="thumb"><img alt="" loading="lazy" decoding="async" src="/api/thumb?p=${p}" onerror="this.parentNode.innerHTML=icon('image')"></div>
    <div class="meta"><div class="description"><div class="name">${name}</div>
      <div class="details"><span>${ext}</span><span class="size">${fmt(e.size)}</span></div>
    </div>${geo}</div></a>`;
}
function render() {
  if (listed === null) return;
  const selected = $("scope").querySelector(`[data-scope="${scope}"]`);
  $("scope").querySelectorAll("button").forEach(b => pressed(b, b === selected));
  $("heading").textContent = selected.textContent;
  const list = matching(), folders = list.filter(e => e.type === "dir");
  images = list.filter(e => e.type !== "dir");
  const section = (title, items) => items.length ? `<section><h2 class="section-title">${title}<span>${items.length.toLocaleString()}</span></h2>
    <div class="cards">${items.map(card).join("")}</div></section>` : "";
  const filtered = scope !== "all" || $("filter").value.trim();
  $("grid").innerHTML = section(T.folders, folders) + section(T.images, images) ||
    `<div class="empty">${icon(filtered ? "search" : "files")}${filtered ? T.noMatch : T.empty}
       ${filtered ? `<button class="outline" onclick="clearFilters()">${T.clear}</button>` : ""}</div>`;
}
$("filter").addEventListener("input", () => { render(); window.scrollTo(0, 0); });

function showBrowser() {
  document.body.classList.remove("viewing", "adjopen");
  $("adjbtn").setAttribute("aria-expanded", "false");
  cancelPick();
  current = null; OV.image = null; OV.list = []; OV.selected = null; OV.imgReady = false; OV.token++;
  if (osd) osd.close();
  clearTimeout(OV.timer); pickClose(); dirPickClose(); anResetSlide();
}
function zoomBy(factor) {
  const item = osd && osd.world.getItemAt(0);
  if (!item) return;
  if (factor) osd.viewport.zoomBy(factor);
  else osd.viewport.zoomTo(item.imageToViewportZoom(1));
  osd.viewport.applyConstraints();
}
function updateZoomLimit() {
  const item = osd.world.getItemAt(0);
  if (!item) return;
  // Always allow actual size, even if a small image was scaled up to fill the window.
  const vp = osd.viewport;
  vp.minZoomLevel = Math.min(vp.getHomeZoom() * vp.minZoomImageRatio, item.imageToViewportZoom(1));
}
// Gallery browsing can start while the two deferred viewer libraries load.
const viewerReady = new Promise(resolve => document.addEventListener("DOMContentLoaded", resolve, {once:true}));
async function showImage(name, id) {
  const p = join(dir, name); current = name;
  document.body.classList.add("viewing");
  $("title").textContent = name; $("title").title = name;
  const pos = images.findIndex(e => e.name === name);
  $("index").innerHTML = pos < 0 ? "" : `<b>${pos+1}</b> / ${images.length}`;
  document.querySelectorAll(".pager button").forEach(b => b.disabled = images.length < 2);
  $("dims").textContent = T.loading; $("dims").title = ""; $("zoom").textContent = "–"; $("scale").hidden = true;
  $("viewerState").hidden = false; $("viewerState").textContent = T.loading;
  if (OV.image !== p) { anResetSlide(); CLS.filter = ""; $("ovcf").value = ""; }
  AN.hash = location.hash;
  cancelPick();
  OV.image = p; OV.list = []; OV.selected = null; OV.imgReady = false; OV.token++; curInfo = null; xfLoad(p); drawSel(); ovUpdate();
  anInit(p);
  let info;
  try {
    [info] = await Promise.all([readJSON("/api/info?p=" + enc(p)), viewerReady]);
    if (!window.OpenSeadragon) throw new Error(T.noViewer);
  } catch (err) {
    if (id !== requestId) return;
    $("dims").textContent = ""; if (osd) osd.close();
    $("viewerState").innerHTML = `${icon("alert")}<span>${esc(err.message)}</span>
      <button onclick="window.OpenSeadragon ? route() : location.reload()">${T.retry}</button>`;
    return;
  }
  if (id !== requestId) return;
  remember(p);
  curInfo = info;
  const pr = info.props || {};
  mpp = pr.mpp_x ? parseFloat(pr.mpp_x) : null;
  $("dims").textContent = `${info.width.toLocaleString()} × ${info.height.toLocaleString()} px` +
    (pr.objective ? ` · ${pr.objective}×` : "") + (mpp ? ` · ${mpp.toFixed(3)} µm/px` : "") + (pr.vendor ? ` · ${pr.vendor}` : "") +
    (pr.format && pr.format !== "PNG" && pr.format !== "JPEG" ? ` · ${pr.format}${pr.levels ? " " + pr.levels + T.levels : ""}` : "");
  $("dims").title = $("dims").textContent;
  const source = { width: info.width, height: info.height, tileSize: info.tileSize, tileOverlap: info.overlap,
    minLevel: 0, maxLevel: info.maxLevel, getTileUrl: (l, x, y) => `/api/tile?p=${enc(p)}&l=${l}&x=${x}&y=${y}` };
  if (!osd) {
    osd = OpenSeadragon({ element: $("osd"), showNavigationControl: false, showNavigator: true, navigatorPosition: "BOTTOM_RIGHT",
      navigatorSizeRatio: 0.145, navigatorMaintainSizeRatio: true,
      navigatorBackground: "#17181a", navigatorBorderColor: "#ffffff52", navigatorDisplayRegionColor: "#0a84ff",
      maxZoomPixelRatio: 4, visibilityRatio: 0.2, constrainDuringPan: false,
      animationTime: matchMedia("(prefers-reduced-motion: reduce)").matches ? 0.01 : 0.38, springStiffness: 9,
      zoomPerScroll: 1.35, imageLoaderLimit: 8, timeout: 60000, preserveViewport: false, gestureSettingsMouse: { clickToZoom: false },
      smoothTileEdgesMinZoom: Infinity,      // OSD 4.1's edge-smoothing sketch path drops viewport flip above 110% zoom
      subPixelRoundingForTransparency: OpenSeadragon.SUBPIXEL_ROUNDING_OCCURRENCES.ALWAYS });   // no hairline seams between tiles
    osd.addHandler("animation", hud); osd.addHandler("open", hud);
    osd.addHandler("open", () => {
      $("viewerState").hidden = true; updateZoomLimit(); xfApply(false); fitHome(true);
      OV.imgReady = true; OV.layer = null; OV.key = ""; ovLayerRefresh(); drawSel(); drawEdit();
    });
    osd.addHandler("update-viewport", drawSel);
    osd.addHandler("resize", () => { updateZoomLimit(); hud(); drawSel(); drawEdit(); });
    osd.addHandler("rotate", () => { drawSel(); drawEdit(); });
    osd.addHandler("flip", () => { drawSel(); drawEdit(); });
    osd.addHandler("canvas-key", e => { e.preventDefaultAction = true; });
    osd.addHandler("canvas-click", e => {
      // OSD 4.1.1 pre-flips click positions but not press/drag positions. Use raw pixels for both.
      if (e.quick && !AN.tool) ovClick(canvasPoint(e.originalEvent));
    });
    edInstall();
    osd.addHandler("tile-drawing", adjDraw);
    if (osd.navigator) osd.navigator.addHandler("tile-drawing", adjDraw);
  }
  osd.open(source);
  ovInit(p); anRender();
}
function hud() {
  if (!osd || !osd.world.getItemAt(0)) return;
  const item = osd.world.getItemAt(0);
  const z = item.viewportToImageZoom(osd.viewport.getZoom(true));       // screen px per image px
  $("zoom").textContent = `${(z * 100).toFixed(z < 0.1 ? 1 : 0)}%`;
  if (mpp) {
    const umPerScreenPx = mpp / z, target = 120 * umPerScreenPx;
    const nice = [1,2,5,10,20,50,100,200,500,1000,2000,5000,10000].find(v => v >= target * 0.5) || target;
    $("scalebar").style.width = (nice / umPerScreenPx) + "px";
    $("scaletext").textContent = nice >= 1000 ? (nice / 1000) + " mm" : nice + " µm"; $("scale").hidden = false;
  }
}
function back() { openDir(dir); }
function step(d) {
  if (!current || images.length < 2) return;
  let i = images.findIndex(e => e.name === current); i = (i + d + images.length) % images.length;
  openImage(images[i].name);
}
function toggleFull() { document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen(); }
document.addEventListener("fullscreenchange", () => {
  const full = !!document.fullscreenElement;
  label($("fullbtn"), full ? T.exit : T.full);
  $("fullbtn").innerHTML = icon(full ? "exit" : "full");
});
document.addEventListener("keydown", e => {
  if ($("dirpick").open || $("ovpick").open || $("help").open) return;
  if (compact.matches && !current && e.key === "Escape" && !document.body.classList.contains("collapsed")) { setSidebar(false); return; }
  if (!e.isComposing && window.parent !== window) {
    const key = e.key.toLowerCase();
    if ((e.metaKey || e.ctrlKey) && (key === "l" || (e.shiftKey && key === "g"))) {
      e.preventDefault(); goToFolder(); return;
    }
    if (e.target.id === "filter" && key === "enter" && /^(?:\/|~\/|[a-z]:[\\/]|\\\\)/i.test(e.target.value.trim())) {
      e.preventDefault(); goToFolder(e.target.value.trim()); return;
    }
  }
  if ((e.metaKey || e.ctrlKey) && e.key === "o" && window.parent !== window) {
    e.preventDefault(); window.parent.postMessage({type:"peek-local"}, "*"); return;
  }
  if (e.target.closest("button.locate") && (e.key === "Enter" || e.key === " ")) return;
  if (e.isComposing || edKeyDown(e)) return;
  if (["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName)) {
    if (e.key === "Escape") {
      if (e.target.id === "filter") { e.target.value = ""; render(); }
      if (e.target.id === "ovcf") { e.target.value = ""; CLS.filter = ""; ovPanelRender(); }
      e.target.blur();
    }
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "?") { e.preventDefault(); $("help").showModal(); return; }
  if (current) {
    if (e.code === "Space" && !e.repeat) { AN.space = true; if (AN.tool) e.preventDefault(); return; }
    if (e.key === "Escape") { if (OV.selected || OV.pick) { cancelPick(); OV.selected = null; drawSel(); ovPanelRender(); } else back(); }
    else if (e.key === "ArrowRight") step(1); else if (e.key === "ArrowLeft") step(-1);
    else if (e.key === "+" || e.key === "=") zoomBy(1.4);
    else if (e.key === "-") zoomBy(1/1.4);
    else if (e.code === "Digit0" && e.shiftKey) xfReset();
    else if (e.key === "0") fitHome(); else if (e.key === "f") toggleFull();
    else if (e.key === "r") xfRotate(90); else if (e.key === "R") xfRotate(-90);
    else if (e.key === "[") xfRotate(-5); else if (e.key === "]") xfRotate(5);
    else if (e.key === "{") xfRotate(-1); else if (e.key === "}") xfRotate(1);
    else if (e.key === "x" || e.key === "X") xfFlip("h"); else if (e.key === "y" || e.key === "Y") xfFlip("v");
    else if (e.key === "i" || e.key === "I") adjInvert();
    else if (e.key === "o") setPanel(!ovPanel); else if (e.key === "b") adjPanel();
    else if (e.key === "v") anToggleShow();
    else if (e.key === "h") ovToggle("show"); else if (e.key === "a") ovToggle("a");
    else if (e.key === "d") ovToggle("d"); else if (e.key === "F") ovToggle("fd");
  } else if (e.key === "/") { e.preventDefault(); $("filter").focus(); }
});
document.addEventListener("keyup", e => { if (e.code === "Space") AN.space = false; });
window.addEventListener("blur", () => { AN.space = false; });

// ─── Reference GeoJSON overlays (read-only) ───────────────────────────────────────
// The server draws them into transparent tiles (a second OpenSeadragon layer); the style
// (which files, classes, colors, fills) is part of the tile URL, so changing it swaps the layer.
const OV = { image: null, list: [], layer: null, key: "", token: 0, imgReady: false, selected: null, timer: null, pick: null };
const store = (s, k, v) => { try { if (v === undefined) return JSON.parse(s.getItem(k)); s.setItem(k, JSON.stringify(v)); } catch (e) { return null; } };
const PREFS = (() => { try { const m = document.cookie.match(/(?:^|; )peek_prefs=([^;]*)/); return m ? JSON.parse(decodeURIComponent(m[1])) || {} : {}; } catch (e) { return {}; } })();
const PREF_OV = ["a", "d", "fa", "fd", "fo", "show", "op", "sort", "tab", "anShow", "anFill"];
function prefsSave() {
  PREFS.ov = {}; for (const k of PREF_OV) if (ovSt[k] !== undefined) PREFS.ov[k] = ovSt[k];
  PREFS.panel = ovPanel ? 1 : 0;
  try { document.cookie = "peek_prefs=" + encodeURIComponent(JSON.stringify(PREFS)) + "; path=/; max-age=31536000; SameSite=Strict"; } catch (e) {}
}
let ovSt = Object.assign({ a: 1, d: 1, fa: 0, fd: 1, fo: 0.37, show: 1, op: 0.9, h: [], c: {}, anShow: 1, anFill: 0 }, store(localStorage, "peek.ovstyle") || {}, PREFS.ov || {});
let ovPanel = PREFS.panel !== undefined ? PREFS.panel === 1 : store(localStorage, "peek.ovpanel") === 1;
document.body.classList.toggle("ovopen", ovPanel);
$("layerbtn").setAttribute("aria-expanded", ovPanel);
const ovSave = () => { store(localStorage, "peek.ovstyle", ovSt); prefsSave(); };
function setPanel(open) {
  ovPanel = open; store(localStorage, "peek.ovpanel", open ? 1 : 0); prefsSave();
  document.body.classList.toggle("ovopen", open);
  $("layerbtn").setAttribute("aria-expanded", open);
  if (open && compact.matches) adjPanel(false);
  requestAnimationFrame(() => { drawSel(); drawEdit(); });
}

// ─── brightness / contrast / gamma / saturation / invert, plus rotate & flip ────────
// Pixel adjustments run in the browser on the image tiles only (OpenSeadragon's tile-drawing
// hook), so overlays keep their colors, nothing is fetched again, and sliders act at once.
// Rotation and horizontal / vertical flips transform the viewport while keeping GeoJSON and
// annotation coordinates in original image pixels.
const normDeg = d => { d = ((d % 360) + 360) % 360; return d > 180 ? d - 360 : d; };
const XF = { rot: 0, fh: false, fv: false };
const xfOsd = s => ({ flip: !!(s.fh !== s.fv), deg: (s.fv ? 180 : 0) + (s.fh !== s.fv ? -s.rot : s.rot) });
const ADJ0 = { b: 0, c: 0, g: 0, s: 100, inv: 0 };
const ADJ = { v: Object.assign({}, ADJ0, PREFS.adj || {}), key: "id", lut: null, sat: 1, raf: 0 };
const adjC = v => Math.pow(2, v / 50), adjG = v => Math.pow(2, -v / 50);     // slider -100…100 → ×¼…×4
function adjCompute() {
  const v = ADJ.v, c = adjC(v.c), off = v.b / 200, g = adjG(v.g), inv = v.inv ? 1 : 0;
  ADJ.sat = v.s / 100;
  const id = !v.b && !v.c && !v.g && v.s === 100 && !inv;
  ADJ.key = id ? "id" : [v.b, v.c, v.g, v.s, inv].join(",");
  const L = new Uint8ClampedArray(256);
  for (let i = 0; i < 256; i++) {
    let x = (i / 255 - 0.5) * c + 0.5 + off;
    x = x <= 0 ? 0 : x >= 1 ? 1 : Math.pow(x, g);
    if (inv) x = 1 - x;
    L[i] = Math.round(x * 255);
  }
  ADJ.lut = L;
  for (const k of ["b", "c", "g", "s"]) slider($("adj-" + k), v[k]);
  $("adjv-b").textContent = (v.b > 0 ? "+" : "") + v.b; $("adjv-c").textContent = "×" + c.toFixed(2);
  $("adjv-g").textContent = g.toFixed(2); $("adjv-s").textContent = v.s + "%";
  pressed($("invbtn"), !!inv);
  xfUi();
}
function adjInvert() { adjSet(Object.assign({}, ADJ.v, { inv: ADJ.v.inv ? 0 : 1 })); }
function xfUi() {
  const r = Math.round(normDeg(XF.rot)), active = r !== 0 || XF.fh || XF.fv;
  slider($("xf-r"), r);
  $("xfv-r").textContent = (r > 0 ? "+" : "") + r + "°";
  pressed($("xf-fh"), XF.fh);
  pressed($("xf-fv"), XF.fv);
  $("xfreset").disabled = !active;
  $("rotbtn").classList.toggle("on", r !== 0);
  $("flipbtn").classList.toggle("on", XF.fh || XF.fv);
  $("flipbtn").querySelector("svg").classList.toggle("flip-v", XF.fv && !XF.fh);
  const parts = [];
  if (r) parts.push("↻ " + (r > 0 ? "+" : "") + r + "°");
  if (XF.fh) parts.push("⇄");
  if (XF.fv) parts.push("⇅");
  const chip = $("xfchip");
  chip.hidden = !parts.length;
  chip.innerHTML = `<b>${parts.join(" · ")}</b>`;
  $("adjbtn").classList.toggle("modified", ADJ.key !== "id" || active);
}
function xfSave() {
  if (!OV.image) return;
  const m = store(sessionStorage, "peek.xf") || {};
  if (!normDeg(XF.rot) && !XF.fh && !XF.fv) delete m[OV.image];
  else m[OV.image] = { rot: normDeg(XF.rot), fh: XF.fh, fv: XF.fv };
  store(sessionStorage, "peek.xf", m);
}
function xfLoad(p) {
  const s = ((store(sessionStorage, "peek.xf") || {})[p]) || {};
  XF.rot = normDeg(s.rot || 0); XF.fh = !!s.fh; XF.fv = !!s.fv;
  xfUi();
}
function fitZoom(deg) {
  const hb = osd.world.getHomeBounds(), r = new OpenSeadragon.Rect(hb.x, hb.y, hb.width, hb.height, deg).getBoundingBox();
  return 1 / Math.max(r.width, r.height * osd.viewport.getAspectRatio());
}
function fitHome(imm) { if (osd && osd.world && osd.world.getItemCount()) osd.viewport.fitBounds(osd.world.getHomeBounds(), !!imm); }
function xfApply(animate) {
  xfUi();
  if (!osd || !osd.viewport) return;
  const hasImg = osd.world && osd.world.getItemCount() > 0;
  const wasFit = hasImg && osd.viewport.getZoom() <= fitZoom(osd.viewport.getRotation()) * 1.04;
  const want = xfOsd(XF);
  if (osd.viewport.getFlip() !== want.flip) { osd.viewport.setFlip(want.flip); animate = false; }
  const cur = osd.viewport.getRotation();
  let diff = ((want.deg - cur) % 360 + 360) % 360;
  if (diff > 180) diff -= 360;
  osd.viewport.setRotation(cur + diff, !animate);
  if (wasFit && diff) fitHome(!animate);
  drawSel(); drawEdit();
}
function xfRotate(delta) { XF.rot = normDeg(XF.rot + delta); xfSave(); xfApply(Math.abs(delta) >= 45); }
function xfSetAngle(deg) { XF.rot = normDeg(deg); xfSave(); xfApply(false); }
function xfFlip(axis) {
  XF.rot = normDeg(-XF.rot);
  if (axis === "v") XF.fv = !XF.fv; else XF.fh = !XF.fh;
  xfSave(); xfApply(false);
}
function xfReset() { XF.rot = 0; XF.fh = false; XF.fv = false; xfSave(); xfApply(false); }
function xfChip(e) { if (e && e.altKey) xfReset(); else adjPanel(); }
function adjDraw(e) {                    // a tile is about to be drawn: bring its pixels up to date
  const v = e.eventSource;
  if (!v || e.tiledImage !== v.world.getItemAt(0)) return;        // the image only, not the overlays
  const r = e.rendered, cv = r && r.canvas;
  if (!cv || (cv._adj || "id") === ADJ.key) return;
  // OpenSeadragon keeps only this drawn copy of a tile, so the original pixels are kept
  // beside it the first time the tile is changed
  const o = cv._orig || (cv._orig = r.getImageData(0, 0, cv.width, cv.height));
  cv._adj = ADJ.key;
  if (ADJ.key === "id") { r.putImageData(o, 0, 0); return; }
  const d = new ImageData(new Uint8ClampedArray(o.data), o.width, o.height), p = d.data, L = ADJ.lut, s = ADJ.sat;
  if (s === 1) { for (let i = 0; i < p.length; i += 4) { p[i] = L[p[i]]; p[i + 1] = L[p[i + 1]]; p[i + 2] = L[p[i + 2]]; } }
  else for (let i = 0; i < p.length; i += 4) {
    const R = L[p[i]], G = L[p[i + 1]], B = L[p[i + 2]], y = 0.299 * R + 0.587 * G + 0.114 * B;
    p[i] = y + (R - y) * s; p[i + 1] = y + (G - y) * s; p[i + 2] = y + (B - y) * s;
  }
  r.putImageData(d, 0, 0);
}
function adjSet(v) {
  ADJ.v = Object.assign({}, ADJ0, v); adjCompute();
  PREFS.adj = ADJ.v; prefsSave();
  if (!ADJ.raf) ADJ.raf = requestAnimationFrame(() => {
    ADJ.raf = 0;
    for (const v of [osd, osd && osd.navigator])      // forceRedraw() alone does not redraw the tiles
      if (v && v.world) { const it = v.world.getItemAt(0); if (it) it._needsDraw = true; v.forceRedraw(); }
  });
}
function adjPanel(open) {
  open = open === undefined ? !document.body.classList.contains("adjopen") : open;
  document.body.classList.toggle("adjopen", open);
  $("adjbtn").setAttribute("aria-expanded", open);
  if (open && compact.matches && ovPanel) setPanel(false);
}
function adjAuto() {                     // stretch what is on screen to the full range, like QuPath's "Auto"
  const item = osd && osd.world.getItemAt(0); if (!item) return;
  const hist = new Uint32Array(256), cv = document.createElement("canvas"), ctx = cv.getContext("2d", { willReadFrequently: true });
  cv.width = cv.height = 64; let n = 0;
  for (const t of (item.lastDrawn || [])) {
    const r = t.getCanvasContext && t.getCanvasContext(), c = r && r.canvas;
    if (!c) continue;
    let p;
    if (c._orig) { p = c._orig.data; } else { ctx.drawImage(c, 0, 0, 64, 64); p = ctx.getImageData(0, 0, 64, 64).data; }
    const step = c._orig ? 4 * Math.max(1, Math.floor(p.length / 4 / 4096)) : 4;  // about 4096 pixels a tile
    for (let i = 0; i < p.length; i += step) { hist[(0.299 * p[i] + 0.587 * p[i + 1] + 0.114 * p[i + 2]) | 0]++; n++; }
  }
  if (!n) return;
  const q = f => { let a = 0; for (let i = 0; i < 256; i++) { a += hist[i]; if (a >= f * n) return i / 255; } return 1; };
  const lo = q(0.005), hi = Math.max(q(0.995), lo + 0.02), c = 1 / (hi - lo), off = -0.5 - (lo - 0.5) * c;
  const clamp = (x, a, b) => Math.max(a, Math.min(b, Math.round(x)));
  adjSet({ b: clamp(off * 200, -100, 100), c: clamp(50 * Math.log2(c), -100, 100), g: 0, s: ADJ.v.s, inv: ADJ.v.inv });
}
for (const k of ["b", "c", "g", "s"]) {
  const el = $("adj-" + k);
  el.addEventListener("input", () => adjSet(Object.assign({}, ADJ.v, { [k]: +el.value })));
  el.addEventListener("dblclick", () => adjSet(Object.assign({}, ADJ.v, { [k]: ADJ0[k] })));
}
$("xf-r").addEventListener("input", e => xfSetAngle(+e.target.value));
$("xf-r").addEventListener("dblclick", () => xfSetAngle(0));
adjCompute();

// which overlays the user added to (or removed from) an image, kept for this tab
function ovMark(p, id, add) {
  for (const [k, on] of [["peek.ov.add", add], ["peek.ov.del", !add]]) {
    const m = store(sessionStorage, k) || {}; const s = new Set(m[p] || []);
    on ? s.add(id) : s.delete(id); m[p] = [...s]; store(sessionStorage, k, m);
  }
}
const ovMarked = (p, k) => (store(sessionStorage, k) || {})[p] || [];

async function ovInit(p) {
  let auto = [];
  try { auto = await (await viewFetch("/api/ov/auto?p=" + enc(p))).json(); } catch (e) {}
  if (OV.image !== p || !Array.isArray(auto)) return;
  const del = new Set(ovMarked(p, "peek.ov.del"));
  const list = auto.filter(o => !del.has(o.id || "file:" + o.file));
  const extra = ovMarked(p, "peek.ov.add").filter(id => !list.some(o => o.id === id));
  if (extra.length) {
    try {
      const st = await (await fetch("/api/ov/status?ids=" + extra.map(enc).join(","))).json();
      list.push(...st.filter(o => o.state !== "gone"));
    } catch (e) {}
  }
  if (OV.image !== p) return;
  OV.list = list.concat(OV.list.filter(o => o.state === "uploading"));
  ovUpdate();
}
function ovUpdate() { ovPanelRender(); ovPoll(); ovLayerRefresh(); }
function ovPoll() {
  clearTimeout(OV.timer);
  const ids = OV.list.filter(o => o.id && (o.state === "loading" || o.state === "queued")).map(o => o.id);
  if (!ids.length) return;
  const p = OV.image;
  OV.timer = setTimeout(async () => {
    let st = [];
    try { st = await (await fetch("/api/ov/status?ids=" + ids.map(enc).join(","))).json(); } catch (e) {}
    if (OV.image !== p) return;
    for (const s of st) {
      const o = OV.list.find(o => o.id === s.id); if (!o) continue;
      Object.assign(o, s); if (s.state === "error" && !o.auto) ovMark(p, s.id, false);   // don't bring it back on refresh
    }
    ovUpdate();
  }, 600);
}
function b64url(s) {
  let bin = ""; for (const b of new TextEncoder().encode(s)) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function ovStyleKey(includeHidden = false) {
  const ids = OV.list.filter(o => o.state === "ready").map(o => o.id);
  if (!ids.length || (!ovSt.show && !includeHidden)) return "";
  return b64url(JSON.stringify({ o: ids, h: ovSt.h, c: ovSt.c, a: ovSt.a, d: ovSt.d, fa: ovSt.fa, fd: ovSt.fd, fo: ovSt.fo }));
}
function ovLayerRefresh() {
  if (!osd || !curInfo || !OV.imgReady) return;
  const key = ovStyleKey();
  if (key === OV.key) { if (OV.layer) OV.layer.setOpacity(ovSt.op); return; }
  cancelPick();
  OV.key = key; const token = ++OV.token; OV.layer = null;
  // remove every overlay layer except `keep` (several can pile up when the style changes quickly)
  const drop = keep => { if (token !== OV.token) return; const main = osd.world.getItemAt(0);
    for (let i = osd.world.getItemCount() - 1; i >= 1; i--) { const it = osd.world.getItemAt(i); if (it !== keep && it !== main) osd.world.removeItem(it); } };
  const s = OV.selected;                       // the selected object was hidden: let it go
  if (s && (!key || ovSt.h.includes(s.class) || !(["annotation", "tma"].includes(s.type) ? ovSt.a : ovSt.d))) {
    OV.selected = null; drawSel(); ovSelectionDetails(); ovRoiHighlightSel(false);
  }
  if (!key) { drop(null); return; }
  const p = OV.image, info = curInfo;
  osd.addTiledImage({ opacity: ovSt.op, tileSource: { width: info.width, height: info.height, tileSize: info.tileSize,
    tileOverlap: info.overlap, minLevel: 0, maxLevel: info.maxLevel,
    getTileUrl: (l, x, y) => `/api/ov/tile?p=${enc(p)}&s=${key}&l=${l}&x=${x}&y=${y}` },
    success: e => {
      if (token !== OV.token) { osd.world.removeItem(e.item); return; }
      OV.layer = e.item;
      const done = () => drop(e.item);                    // old layers go once the new one is drawn: no flash
      e.item.addOnceHandler("fully-loaded-change", done); setTimeout(done, 2500);
    } });
}
function ovToggle(k) {
  ovSt[k] = ovSt[k] ? 0 : 1; ovSave(); ovPanelRender(); ovLayerRefresh();
}
for (const [id, k] of [["ovA", "a"], ["ovD", "d"], ["ovFA", "fa"], ["ovFD", "fd"], ["ovShow", "show"]])
  $(id).addEventListener("change", e => { ovSt[k] = e.target.checked ? 1 : 0; ovSave(); ovLayerRefresh(); ovPanelRender(); e.target.blur(); });
function toggleInspectorControl(button, open) {
  const target = $(button.getAttribute("aria-controls"));
  target.hidden = !(open ?? target.hidden);
  button.setAttribute("aria-expanded", String(!target.hidden));
  if (!target.hidden && button.id === "newClassToggle") $("annewcls").focus();
}
$("ovAdjust").onclick = e => toggleInspectorControl(e.currentTarget);
$("newClassToggle").onclick = e => toggleInspectorControl(e.currentTarget);
function opacityValues() {
  slider($("ovOp"), ovSt.op);
  slider($("ovFO"), ovSt.fo);
  $("opValue").value = Math.round(ovSt.op * 100) + "%";
  $("foValue").value = Math.round(ovSt.fo * 100) + "%";
}
$("ovOp").addEventListener("input", e => { ovSt.op = +e.target.value; opacityValues(); ovSave(); if (OV.layer) OV.layer.setOpacity(ovSt.op); });
$("ovFO").addEventListener("input", e => {          // new tiles: wait until the slider rests a moment
  ovSt.fo = +e.target.value; opacityValues(); ovSave(); clearTimeout(OV.foTimer); OV.foTimer = setTimeout(ovLayerRefresh, 180); });
// ── classes: many of them (score bins, derived classes …) → filter, all / none / invert,
// groups by common prefix, Shift-click for a range, ⌥-click to see only one
const natural = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" }).compare;
const CLS = { all: [], shown: [], anchor: null, filter: "" };      // all classes · rows in display order
ovSt.sort = ovSt.sort || "name"; ovSt.fold = ovSt.fold || [];
function clsGroup(n) {                 // "Tumor: Positive" → Tumor · "MIL NPC-like 000-005%" → MIL NPC-like
  if (!n) return "";
  const i = n.indexOf(": "); if (i > 0) return n.slice(0, i);
  const m = n.match(/^(.*?\S)[\s_-]+[\d.]+(?:\s*[-–~]\s*[\d.]+)?\s*%?$/);
  return m ? m[1] : "";
}
function clsSet(names, show) {
  const s = new Set(ovSt.h);
  for (const n of names) show ? s.delete(n) : s.add(n);
  ovSt.h = [...s]; ovSave(); ovLayerRefresh(); ovPanelRender();
}
const clsMatch = n => { const t = (n || T.unclassified).toLowerCase(); return CLS.filter.split(/\s+/).every(w => t.includes(w)); };
function clsSolo(names) {             // ⌥-click: only these; again on the same ones: everything back
  const only = CLS.all.every(n => names.includes(n) !== ovSt.h.includes(n));
  ovSt.h = only ? [] : CLS.all.filter(n => !names.includes(n)); ovSave(); ovLayerRefresh(); ovPanelRender();
}
$("ovclasses").addEventListener("click", e => {
  const t = e.target;
  const locate = t.closest("button[data-locate]");
  if (locate) { locateClass(locate, e.shiftKey); return; }
  if (t.dataset.tw !== undefined) {                                  // fold / unfold a group
    const k = t.dataset.tw; ovSt.fold = ovSt.fold.includes(k) ? ovSt.fold.filter(x => x !== k) : [...ovSt.fold, k];
    ovSave(); ovPanelRender(); return;
  }
  if (t.dataset.grp !== undefined) {
    e.preventDefault();
    const names = CLS.all.filter(n => clsGroup(n) === t.dataset.grp && clsMatch(n));
    if (e.altKey) clsSolo(names); else clsSet(names, names.some(n => ovSt.h.includes(n)));
    return;
  }
  if (t.dataset.cls === undefined) return;
  e.preventDefault();
  const n = t.dataset.cls, show = ovSt.h.includes(n);
  if (e.altKey) clsSolo([n]);
  else if (e.shiftKey && CLS.anchor !== null && CLS.shown.includes(CLS.anchor)) {
    const a = CLS.shown.indexOf(CLS.anchor), b = CLS.shown.indexOf(n);
    clsSet(CLS.shown.slice(Math.min(a, b), Math.max(a, b) + 1), !ovSt.h.includes(CLS.anchor));
  } else clsSet([n], show);
  CLS.anchor = n;
});
$("ovclasses").addEventListener("change", e => {
  const t = e.target;
  if (t.dataset.col !== undefined) { ovSt.c[t.dataset.col] = t.value; ovSave(); ovLayerRefresh(); t.blur(); }
});
$("ovcf").addEventListener("input", e => { CLS.filter = e.target.value.trim().toLowerCase(); ovPanelRender(); });
$("ovctools").addEventListener("click", e => {
  const act = e.target.closest("button")?.dataset.act; if (!act) return;
  const names = CLS.all.filter(clsMatch);
  if (act === "all") clsSet(names, true);
  else if (act === "none") clsSet(names, false);
  else if (act === "inv") { const s = new Set(ovSt.h); for (const n of names) s.has(n) ? s.delete(n) : s.add(n); ovSt.h = [...s]; ovSave(); ovLayerRefresh(); ovPanelRender(); }
  else if (act === "sort") { ovSt.sort = ovSt.sort === "name" ? "count" : "name"; ovSave(); ovPanelRender(); }
});
function clsRender(cls) {
  CLS.all = [...cls.keys()];
  const many = cls.size > 8;
  $("ovcls").style.display = cls.size ? "" : "none";
  $("ovcf").style.display = many ? "" : "none";
  $("ovclsn").textContent = cls.size > 1 ? `${cls.size - ovSt.h.filter(n => cls.has(n)).length}/${cls.size}` : "";
  const sort = $("ovctools").querySelector('[data-act="sort"]');
  label(sort, ovSt.sort === "name" ? T.bycount : T.byname);
  pressed(sort, ovSt.sort === "count");
  const rows = [...cls].filter(([n]) => clsMatch(n))
    .sort(ovSt.sort === "name" ? (a, b) => (a[0] === "") - (b[0] === "") || natural(a[0], b[0]) : (a, b) => b[1].count - a[1].count);
  const groups = new Map();
  for (const r of rows) { const g = clsGroup(r[0]); if (g) (groups.get(g) || groups.set(g, []).get(g)).push(r); }
  for (const [g, rs] of groups) if (rs.length < 3) groups.delete(g);            // not worth a group
  const data = new Map();
  for (const [name,c] of rows) {
    const group = clsGroup(name);
    const short = groups.has(group) ? name.slice(group.length).replace(/^[:\s_-]+/, "") || name : name;
    const item = c.count === 1 && ROI.p === OV.image ? ROI.byClass.get(name) : null;
    const info = objectInfo({...item, cls:short});
    data.set(name, {...info, name:parseCaption(short).name || T.unclassified});
  }
  const infos = [...data.values()], showScores = infos.some(m => m.score != null);
  const row = ([n, c], inner) => {
    const name = esc(n || T.unclassified), action = c.count > 1 ? T.locateNext : T.locate;
    const info = data.get(n);
    return `<div class="ovc${inner ? " in" : ""}">
      <input type="checkbox" data-cls="${esc(n)}" aria-label="${T.visibility} · ${name}" ${ovSt.h.includes(n) ? "" : "checked"}>
      <input type="color" data-col="${esc(n)}" aria-label="${name}" value="${esc(ovSt.c[n] || c.color)}">
      <button class="locate" data-locate="${esc(n)}" data-count="${c.count}" title="${action} · ${name}" aria-label="${action} · ${name}" ${c.count ? "" : "disabled"}>
        ${metricRow(info, showScores && (info.area || info.score != null))}<span class="cc" ${c.count === 1 && (info.area || info.score != null) ? "hidden" : ""}>${c.count.toLocaleString()}</span>${icon("locate")}
      </button></div>`;
  };
  let h = "", done = new Set(); CLS.shown = [];
  for (const r of rows) {
    const g = clsGroup(r[0]);
    if (!groups.has(g)) { h += row(r); CLS.shown.push(r[0]); continue; }
    if (done.has(g)) continue;
    done.add(g);
    const rs = groups.get(g), on = rs.filter(([n]) => !ovSt.h.includes(n)).length, folded = ovSt.fold.includes(g);
    const sum = rs.reduce((s, [, c]) => s + c.count, 0);
    h += `<div class="ovg"><button class="tw" data-tw="${esc(g)}">${folded ? "▸" : "▾"}</button>
      <input type="checkbox" data-grp="${esc(g)}" ${on ? "checked" : ""} data-mixed="${on && on < rs.length ? 1 : 0}">
      <span class="cn" title="${esc(g)}">${esc(g.replace(/^\d+\.\s+/, ""))}</span>
      <span class="cc">${on}/${rs.length}${sum === rs.length ? "" : " · " + sum.toLocaleString()}</span></div>`;
    if (!folded) for (const x of rs) { h += row(x, g); CLS.shown.push(x[0]); }
  }
  $("ovclasses").innerHTML = metricHead(infos) + h || `<div class="sub">–</div>`;
  $("ovclasses").querySelectorAll("[data-mixed='1']").forEach(i => i.indeterminate = true);
}

function ovStep(o) {
  if (o.state === "queued") return T.queued;
  if (o.state === "uploading") return `${T.uploading} ${o.pct || 0}%`;
  return o.step === "read" ? T.reading : o.step === "parse" ? T.parsing : `${T.indexing} ${o.pct || 0}%`;
}
const fmtv = v => typeof v === "number" ? (Number.isInteger(v) ? v.toLocaleString() : (+v.toPrecision(5)).toString()) : v === null ? "–" : String(v);
function ovPanelRender() {
  const ready = OV.list.filter(o => o.state === "ready");
  const busy = OV.list.some(o => ["queued", "loading", "uploading"].includes(o.state));
  const total = ready.reduce((n, o) => n + o.objects, 0);
  $("ovchip").hidden = !OV.list.length;
  $("ovchip").textContent = (busy && !total ? "…" : total.toLocaleString()) + (ovSt.show ? "" : " ⊘");
  $("ovSourceCount").textContent = OV.list.length || "";
  $("ovfiles").innerHTML = OV.list.length ? OV.list.map((o, i) => {
    let st;
    if (o.state === "ready") st = `<span class="count" title="${o.objects.toLocaleString()}${T.objects}">${o.objects.toLocaleString()}</span>`;
    else if (o.state === "available") st = `<button class="lnk" onclick="ovLoadAt(${i})">${T.load}</button>`;
    else if (o.state !== "error") st = `<span class="sub">${ovStep(o)}</span>`;
    const raw = o.name || o.file || "GeoJSON";
    const short = raw.replace(/\.geojson$/i, "").split("__").pop().replace(/_+/g, " ").trim();
    return `<div class="file-line"><i>${icon("layers")}</i><span class="trunc" title="${esc(raw)}">${esc(short || raw)}</span>${st || ""}
      <button class="square x" aria-label="${T.remove}" title="${T.remove}" onclick="ovRemove(${i})">${icon("close")}</button>
      ${o.error ? `<span class="err">${esc(o.error)}</span>` : ""}</div>`;
  }).join("") : `<div class="empty">${icon("layers")}${T.none}</div>`;
  $("ovopts").style.display = ready.length ? "" : "none";
  $("ovA").checked = !!ovSt.a; $("ovD").checked = !!ovSt.d; $("ovFA").checked = !!ovSt.fa; $("ovFD").checked = !!ovSt.fd;
  opacityValues();
  $("ovShow").checked = !!ovSt.show;
  const cls = CLS.map = new Map();
  for (const o of ready) for (const c of o.classes) {
    const e = cls.get(c.name); if (e) e.count += c.count; else cls.set(c.name, { color: c.color, count: c.count });
  }
  clsRender(cls);
  ovRoiSchedule();
  anRender();
  ovSelectionDetails();
}
function ovSelectionDetails() {
  const s = OV.selected;
  for (const btn of $("ovclasses").querySelectorAll("button[data-locate]")) {
    const active = !!s && btn.dataset.locate === s.class, total = +btn.dataset.count;
    btn.parentElement.classList.toggle("on", active);
    btn.setAttribute("aria-current", String(active));
    btn.querySelector(".cc").textContent = (active && s.position != null && total > 1 ? (s.position + 1) + "/" : "") + total.toLocaleString();
  }
  const canCopy = s && s.rings && s.rings.some(r => r.closed && !r.point) && !(CONF.locked && !AN.dir);
  renderSelection($("ovsel"), s, false, canCopy);
}
function ovAdd(info) {
  const i = OV.list.findIndex(o => o.id && o.id === info.id);
  if (i >= 0) Object.assign(OV.list[i], info); else OV.list.push(info);
}
async function ovLoadPath(rel, at) {
  const p = OV.image;
  let r;
  try { r = await (await fetch("/api/ov/load?f=" + enc(rel))).json(); } catch (e) { r = { error: String(e) }; }
  if (!r.id) r = { name: rel.split("/").pop(), state: "error", error: r.error || "error" };
  else if (r.state !== "error") ovMark(p, r.id, true);
  if (OV.image !== p) return;
  if (at !== undefined && OV.list[at]) { OV.list.splice(at, 1); }
  ovAdd(r); edTab("ov"); setPanel(true); ovUpdate();
}
function ovLoadAt(i) { const o = OV.list[i]; if (o && o.file) ovLoadPath(o.file, i); }
function ovRemove(i) {
  const o = OV.list[i]; if (!o) return;
  cancelPick();
  if (o.id) ovMark(OV.image, o.id, false); else if (o.file) ovMark(OV.image, "file:" + o.file, false);
  if (o.xhr) o.xhr.abort();
  OV.list.splice(i, 1); OV.selected = null; drawSel(); ovUpdate();
}
function ovUpload(file) {
  const p = OV.image;
  const o = { id: null, name: file.name, size: file.size, state: "uploading", pct: 0 };
  OV.list.push(o); edTab("ov"); setPanel(true); ovUpdate();
  const x = new XMLHttpRequest(); o.xhr = x;
  x.open("POST", "/api/ov/upload?name=" + enc(file.name));
  x.upload.onprogress = e => { if (e.lengthComputable) { o.pct = Math.round(100 * e.loaded / e.total); ovPanelRender(); } };
  x.onload = () => {
    let r; try { r = JSON.parse(x.responseText); } catch (e) { r = { error: x.statusText || T.uploadfail }; }
    delete o.xhr;
    if (r.id) { Object.assign(o, r); ovMark(p, r.id, true); } else Object.assign(o, { state: "error", error: r.error || T.uploadfail });
    if (OV.image === p) ovUpdate();
  };
  x.onerror = () => { delete o.xhr; Object.assign(o, { state: "error", error: T.uploadfail }); if (OV.image === p) ovUpdate(); };
  x.send(file);
}
$("ovfile").addEventListener("change", e => { for (const f of e.target.files) ovUpload(f); e.target.value = ""; });
let dragDepth = 0;
const isFileDrag = e => current && e.dataTransfer && [...e.dataTransfer.types].includes("Files");
window.addEventListener("dragenter", e => { if (!isFileDrag(e)) return; e.preventDefault(); dragDepth++; $("drop").style.display = "flex"; });
window.addEventListener("dragover", e => { if (isFileDrag(e)) e.preventDefault(); });
window.addEventListener("dragleave", e => { if (!isFileDrag(e)) return; if (--dragDepth <= 0) { dragDepth = 0; $("drop").style.display = "none"; } });
window.addEventListener("drop", e => {
  if (!isFileDrag(e)) return; e.preventDefault(); dragDepth = 0; $("drop").style.display = "none";
  for (const f of e.dataTransfer.files) ovUpload(f);
});

// picking a file on the server: the image's folder, with its subfolders
let pkDir = "";
async function ovPick(d) {
  pkDir = d === undefined ? dir : d;
  if (!$("ovpick").open) $("ovpick").showModal(); $("pkpath").textContent = "/" + pkDir; $("pklist").innerHTML = `<div class="empty">${T.loading}</div>`;
  let r; try { r = await (await viewFetch("/api/list?ov=1&p=" + enc(pkDir))).json(); } catch (e) { r = { error: String(e) }; }
  if (r.error) { $("pklist").innerHTML = `<div class="empty err">${esc(r.error)}</div>`; return; }
  pkDir = r.path;
  const up = pkDir ? `<button onclick="ovPick(${esc(JSON.stringify(pkDir.split("/").slice(0, -1).join("/")))})">${icon("up")} ${T.up}</button>` : "";
  const ds = r.entries.filter(e => e.type === "dir"), fs = r.entries.filter(e => e.type === "geojson");
  $("pklist").innerHTML = up + ds.map(e => `<button onclick="ovPick(${esc(JSON.stringify(join(pkDir, e.name)))})">${icon("files")} ${esc(e.name)}</button>`).join("") +
    fs.map(e => `<button onclick="pickClose();ovLoadPath(${esc(JSON.stringify(join(pkDir, e.name)))})">${icon("layers")} ${esc(e.name)}<span class="sub">${fmt(e.size)}</span></button>`).join("") +
    (fs.length ? "" : `<div class="empty">${T.pickempty}</div>`);
}
function pickClose() { $("ovpick").close(); }
for (const modal of document.querySelectorAll("dialog")) modal.addEventListener("click", e => { if (e.target === modal) modal.id === "dirpick" ? dirPickClose() : modal.close(); });

// clicking an object: ask the server what is there, outline it in yellow (like QuPath)
async function ovClick(pos) {
  if (!osd || !osd.world.getItemAt(0)) return;
  cancelPick();
  const pt = edPoint(pos), tol = 5 / edZoom();
  const hitId = anHit(pt, tol);
  const bar = document.body.classList.contains("annot");
  if (hitId) {
    if (!bar) { edTab("an"); setPanel(true); }
    anSelect(hitId, false);
    return;
  }
  if (AN.sel) { AN.sel = null; anMsg(""); anRender(); drawEdit(); }
  if (!OV.key) { if (OV.selected) { OV.selected = null; drawSel(); ovPanelRender(); } return; }
  const key = OV.key, p = OV.image, pick = OV.pick = new AbortController();
  let r = {};
  try { r = await (await fetch(`/api/ov/hit?p=${enc(p)}&s=${key}&x=${pt[0]}&y=${pt[1]}&t=${tol}`, {signal:pick.signal})).json(); } catch (e) {}
  if (OV.pick !== pick || OV.image !== p) return;
  OV.pick = null;
  OV.selected = r && r.rings ? r : null;
  if (OV.selected && !bar) { edTab("ov"); setPanel(true); }
  drawSel(); ovPanelRender(); ovRoiHighlightSel(true);
}

// ── Read-only Ranked ROI List in Reference Overlays (label · area · tumor score + click-to-fly) ──
const ROI = { key: "", p: "", token: 0, byClass: new Map(), items: [], total: 0, tooMany: false, capped: false, hasScore: false, filter: "", timer: null };
ovSt.roisort = ovSt.roisort || "score";

// Keep original labels intact for filtering, editing and export. Parse only explicitly
// tagged measurements in the display copy, never a range or a sample identifier.
function parseCaption(raw) {
  const bits = String(raw || "").split("|").map(x => x.trim());
  let name = bits.shift(), area = null, score = null;
  for (const bit of bits) {
    const a = bit.match(/^(?:area\s*[:=]?\s*)?([\d,]+(?:\.\d+)?)\s*(k?)\s*([uµμm]m)(?:\^?2|²)$/i);
    const s = bit.match(/^score\s*[:=]?\s*([+-]?\d+(?:\.\d+)?)$/i);
    if (a) area = +a[1].replace(/,/g,"") * (a[2] ? 1000 : 1) * (a[3].toLowerCase() === "mm" ? 1e6 : 1);
    else if (s) score = +s[1];
    else if (bit) name += " | " + bit;
  }
  const ranked = name.match(/^(?:.*?:\s*)?#(\d+)\s+(.+)$/);
  return {name:ranked ? ranked[2] : name, rank:ranked ? +ranked[1] : null, area, score};
}
function anMeasurements(extra) {
  if (!extra) return {pairs:[]};
  const values = extra.measurements;
  const scalar = ([k,v]) => k && (typeof v === "number" || typeof v === "string" || typeof v === "boolean");
  const measurements = (Array.isArray(values) ? values.map(v => [v?.name, v?.value]) : Object.entries(values || {})).filter(scalar);
  const props = Object.entries(extra).filter(([k,v]) => k !== "measurements" && k !== "peek_geometry_edited" && scalar([k,v]));
  const primary = workingMetrics(measurements), fallback = workingMetrics(props);
  return {pairs:measurements.concat(props), score:primary.score ?? fallback.score,
    rank:primary.rank ?? fallback.rank, area_um2:primary.area_um2 ?? fallback.area_um2};
}
function workingMetrics(pairs) {
  const data = new Map();
  for (const [key, v] of pairs) {
    const k = String(key).toLowerCase().replace(/[µμ]/g, "u").replace(/²/g,"2").replace(/\^/g,"").replace(/[^a-z0-9]+/g,"_").replace(/^_|_$/g,"");
    const value = typeof v === "string" && v.trim() ? Number(v) : v;
    if (!data.has(k) && Number.isFinite(value)) data.set(k, value);
  }
  const first = (...keys) => keys.map(k => data.get(k)).find(Number.isFinite);
  return {score:first("mean_prob","mean_probability","tumor_score","tumour_score","score","prob","probability","confidence"),
    area_um2:first("area_um2") ?? (data.has("area_mm2") ? data.get("area_mm2") * 1e6 : null),
    rank:first("rank_on_slide","rank")};
}
function objectInfo(it, working = false) {
  const cls = parseCaption(it.cls ?? it.class), nm = parseCaption(it.name);
  const data = working ? anMeasurements(it.extra) : it;
  const pairs = working ? data.pairs : (it.props || []);
  const score = data.score ?? cls.score ?? nm.score;
  const rank = data.rank ?? cls.rank ?? nm.rank;
  const rawName = (cls.rank != null ? cls.name : nm.name || cls.name) || T.unclassified;
  const name = rank > 0 ? rawName.replace(/^Top[- ]?\d+\s+/i, "") : rawName;
  const px = working ? anItemArea(it) : it.area;
  const sy = Number(curInfo?.props?.mpp_y);
  const scale = mpp > 0 ? mpp * (sy > 0 ? sy : mpp) : 0;
  const measured = it.partial || it.extra?.peek_geometry_edited ? null : data.area_um2 ?? cls.area ?? nm.area;
  const physical = measured > 0 ? measured : px > 0 && scale ? px * scale : null;
  const area = physical || (px > 0 ? px : null);
  return {name, rank, score:Number.isFinite(score) ? score : null, pairs,
    area, physical, measured, unit:physical ? "µm²" : "px²"};
}
function objectTitle(info) {
  const rank = info.rank > 0 ? `<span class="rk">#${esc(info.rank)}</span>` : "";
  return rank + esc(info.name);
}
function areaMarkup(info, compact = false) {
  if (!info.area) return "";
  let value = info.area, unit = info.unit, suffix = "";
  if (info.physical >= 1e6) { value /= 1e6; unit = "mm²"; }
  if (compact && value >= 10000) {
    const big = value >= 1e6;
    value /= big ? 1e6 : 1000; suffix = big ? "M" : "k";
  }
  const digits = suffix ? 1 : unit === "mm²" || value < 1 ? 3 : value < 100 ? 2 : 1;
  const label = value.toLocaleString(ZH ? "zh-CN" : "en-US", {maximumFractionDigits:digits});
  return `<span class="metric-area" title="${info.area.toLocaleString()} ${unit === "mm²" ? "µm²" : unit}">${label}${suffix} <span class="unit">${unit}</span></span>`;
}
function scoreMarkup(score) {
  return score == null ? "" : `<span class="score" title="${T.score} · ${score}" aria-label="${T.score} ${score.toFixed(3)}">${score.toFixed(3)}</span>`;
}
function metricHead(infos) {
  const area = infos.some(m => m.area), score = infos.some(m => m.score != null);
  if (!area && !score) return "";
  return `<div class="metric-head"><span class="cn">${T.region}</span>${area ? `<span class="area-col">${T.area}</span>` : ""}
    ${score ? `<span class="score-col">${T.score}</span>` : ""}<span class="target-col"></span></div>`;
}
function metricRow(info, showScores) {
  return `<span class="cn">${objectTitle(info)}</span>${areaMarkup(info, true)}${showScores
    ? `<span class="score-wrap">${scoreMarkup(info.score)}</span>` : ""}`;
}
function renderSelection(el, item, working = false, canCopy = false) {
  if (!item) { el.replaceChildren(); delete el.dataset.key; return; }
  const key = working ? item.id : JSON.stringify([item.oid,item.fi,item.ci,item.index]);
  const same = el.dataset.key === key;
  const expanded = same && el.querySelector("details")?.open;
  el.dataset.key = key;
  const info = objectInfo(item, working), col = item.color || anColor(item.cls || "");
  const values = [[T.category, item.cls ?? item.class], [T.label, item.name],
    [T.kind, T.types[item.type] || item.type], [T.source, working ? AN.file : item.overlay], ...info.pairs];
  const rows = values.filter(([k,v]) => v != null && v !== "").map(([k,v]) =>
    `<div><dt>${esc(k)}</dt><dd>${esc(fmtv(v))}</dd></div>`).join("");
  const meter = info.score != null && info.score >= 0 && info.score <= 1
    ? `<span class="score-track" aria-hidden="true"><i style="width:${100 * info.score}%"></i></span>` : "";
  const number = (label, html) => html ? `<div class="sel-number"><span class="caption">${label}</span>${html}</div>` : "";
  el.innerHTML = `<div class="sel-head"><span class="sw" style="background:${esc(col)}"></span>
    <span class="selection-title trunc" title="${esc(info.name)}">${objectTitle(info)}</span>
    ${working ? "" : `<i title="${T.readOnly}" aria-label="${T.readOnly}">${icon("lock")}</i>`}
    <button class="square" data-clear title="${T.clearSel}" aria-label="${T.clearSel}">${icon("close")}</button></div>
    ${info.area || info.score != null ? `<div class="sel-numbers">${number(T.area,areaMarkup(info))}${number(T.score,scoreMarkup(info.score) + meter)}</div>` : ""}
    <div class="sel-footer">${rows ? `<details ${expanded ? "open" : ""}><summary>${T.details}<i>${icon("down")}</i></summary><dl>${rows}</dl></details>` : ""}
      ${canCopy ? `<div class="copyrow"><button onclick="ovCopySelectedToAn()">${icon("copy")}${T.copytoan}</button></div>` : ""}
    </div>`;
  if (!same) el.scrollTop = 0;
  el.querySelector("[data-clear]").onclick = () => {
    if (working) { AN.sel = null; anMsg(""); anRender(); drawEdit(); }
    else { cancelPick(); OV.selected = null; drawSel(); ovSelectionDetails(); ovRoiHighlightSel(false); }
  };
}
function ovRoiSchedule() {
  const ready = OV.list.filter(o => o.state === "ready");
  const key = ready.length && ovSt.show ? ovStyleKey() : "";
  const p = OV.image || "";
  clearTimeout(ROI.timer);
  if (ROI.p !== p) {
    ROI.filter = $("ovrf").value = "";
    ROI.byClass.clear();
    $("ovrois").open = false;
    $("ovrois").style.display = "none";
  }
  if (!key || !p) {
    ++ROI.token;
    ROI.key = ""; ROI.p = ""; ROI.items = []; ROI.total = 0; ROI.tooMany = false; ROI.capped = false;
    $("ovrois").style.display = "none";
    return;
  }
  if (ROI.key === key && ROI.p === p) { ovRoiRender(); return; }
  ROI.timer = setTimeout(() => ovRoiFetch(p, key), 60);
}
async function ovRoiFetch(p, key) {
  const tok = ++ROI.token;
  let r = null;
  try { r = await (await fetch(`/api/ov/items?p=${enc(p)}&s=${key}&limit=500`)).json(); } catch (e) {}
  if (tok !== ROI.token || OV.image !== p || ovStyleKey() !== key) return;
  ROI.key = key; ROI.p = p;
  ROI.items = (r && Array.isArray(r.items)) ? r.items : [];
  ROI.total = (r && r.total) || 0;
  ROI.tooMany = !!(r && r.too_many);
  ROI.capped = !!(r && r.capped);
  ROI.byClass.clear();
  for (const item of ROI.items) {
    item.info = objectInfo(item);
    ROI.byClass.set(item.cls, item);
  }
  ROI.hasScore = ROI.items.some(it => it.info.score != null);
  if (ROI.items.length) {
    const focus = document.activeElement?.dataset.locate;
    clsRender(CLS.map);
    ovSelectionDetails();
    if (focus != null) [...$("ovclasses").querySelectorAll("[data-locate]")].find(b => b.dataset.locate === focus)?.focus({preventScroll:true});
  }
  ovRoiRender();
}
function ovRoiRender() {
  const box = $("ovrois");
  if (ROI.p !== OV.image || !ROI.key || (!ROI.items.length && !ROI.tooMany)) { box.style.display = "none"; return; }
  box.style.display = "";
  if (!box.open) {
    $("ovroisn").textContent = ROI.total.toLocaleString();
    $("ovroilist").replaceChildren();
    return;
  }
  const mode = (!ROI.hasScore && ovSt.roisort === "score") ? "area" : (ovSt.roisort || "score");
  $("ovroisort").innerHTML = icon("sort") + (mode === "score" ? T.byscore : mode === "area" ? T.byarea : T.byname);
  $("ovrf").style.display = (ROI.items.length > 6 || ROI.filter) ? "" : "none";
  $("ovroitools").style.display = ROI.tooMany ? "none" : "";
  if (ROI.tooMany) {
    $("ovroisn").textContent = ROI.total.toLocaleString();
    $("ovroilist").innerHTML = "";
    $("ovroimsg").textContent = T.roitoomany;
    return;
  }
  const words = ROI.filter.split(/\s+/).filter(Boolean);
  const filtered = ROI.items.filter(it => {
    const hay = `${it.name} ${it.cls} ${it.overlay}`.toLowerCase();
    return words.every(w => hay.includes(w));
  });
  filtered.sort(({info:a}, {info:b}) => {
    const score = (b.score ?? -Infinity) - (a.score ?? -Infinity);
    const area = Number(!!b.physical) - Number(!!a.physical) || (b.area || 0) - (a.area || 0);
    const name = natural(a.name, b.name);
    return mode === "score" ? score || area || name : mode === "area" ? area || score || name : name || score;
  });
  $("ovroisn").textContent = `${filtered.length}${ROI.total > filtered.length ? "/" + ROI.total : ""}`;
  $("ovroimsg").textContent = ROI.capped ? T.roicapped : "";
  const sel = OV.selected;
  $("ovroilist").innerHTML = metricHead(filtered.map(it => it.info)) + filtered.map((it, idx) => {
    const isOn = sel && sel.oid === it.oid && sel.fi === it.fi;
    const info = {...it.info, rank:it.info.rank ?? idx+1};
    return `<button class="ovroir${isOn ? " on" : ""}" data-oid="${esc(it.oid)}" data-fi="${it.fi}" data-idx="${idx}" title="${esc(it.cls || it.name)}">
      <span class="sw" style="background:${esc(it.color)}"></span>${metricRow(info, ROI.hasScore)}${icon("locate")}</button>`;
  }).join("");
  ROI._shown = filtered;
}
function ovRoiHighlightSel(scroll) {
  const listEl = $("ovroilist");
  if (!listEl || !$("ovrois").open || $("ovrois").style.display === "none") return;
  const sel = OV.selected;
  let hitEl = null;
  listEl.querySelectorAll(".ovroir").forEach(el => {
    const on = !!(sel && el.dataset.oid === sel.oid && +el.dataset.fi === sel.fi);
    el.classList.toggle("on", on);
    if (on) hitEl = el;
  });
  if (scroll && hitEl && $("ovrois").open) hitEl.scrollIntoView({ block: "nearest" });
}
// Keep even small points at the true center. Only the projected extent changes on rotation.
function focusRegion(box) {
  const item = osd && osd.world.getItemAt(0);
  if (!item || !box || !box.every(Number.isFinite)) return;
  const [x0,y0,x1,y1] = box, w = x1 - x0, h = y1 - y0;
  const vp = osd.viewport, size = vp.getContainerSize(), angle = vp.getRotation() * Math.PI / 180;
  const c = Math.abs(Math.cos(angle)), s = Math.abs(Math.sin(angle));
  const scale = Math.min(size.x / Math.max(80, w*c + h*s), size.y / Math.max(80, w*s + h*c));
  const zoom = Math.min(vp.getMaxZoom(), Math.max(vp.getMinZoom(), item.imageToViewportZoom(scale / 1.65)));
  vp.panTo(item.imageToViewportCoordinates((x0 + x1)/2, (y0 + y1)/2));
  vp.zoomTo(zoom);
}
function cancelPick() {
  if (OV.pick) OV.pick.abort();
  OV.pick = null;
  $("ovclasses").querySelector("[aria-busy]")?.removeAttribute("aria-busy");
  $("ovLocateError").hidden = true;
}
function locateClass(btn, previous) {
  const name = btn.dataset.locate, total = +btn.dataset.count;
  const last = OV.pick?.location || OV.selected;
  const from = last?.class === name && last.position != null ? last.position : (previous ? 0 : -1);
  const position = (from + (previous ? -1 : 1) + total) % total;
  // The class list merges identically named classes across all loaded files.
  let i = position;
  for (const o of OV.list) {
    if (o.state !== "ready") continue;
    const ci = o.classes.findIndex(c => c.name === name);
    if (ci < 0) continue;
    if (i < o.classes[ci].count) {
      return ovSelectRoi(o.id, {ci, index:i, class:name, position}, null, btn);
    }
    i -= o.classes[ci].count;
  }
}
function itemQuery(s) {
  return s.ci == null ? `fi=${s.fi}` : `ci=${s.ci}&i=${s.index}`;
}
async function ovSelectRoi(oid, target, bbox, btn) {
  const p = OV.image;
  if (!p || !OV.imgReady) return;
  cancelPick();
  const pick = OV.pick = new AbortController();
  pick.location = target;
  if (btn) btn.setAttribute("aria-busy", "true");
  let r;
  try {
    const url = `/api/ov/item?p=${enc(p)}&s=${ovStyleKey(true)}&oid=${enc(oid)}&${itemQuery(target)}`;
    r = await (await fetch(url, {signal:pick.signal})).json();
  } catch (_) {}
  if (OV.pick !== pick || OV.image !== p) return;
  OV.pick = null;
  if (btn) btn.removeAttribute("aria-busy");
  if (!r?.rings?.length || !(bbox || r.bbox)) {
    $("ovLocateError").textContent = T.locateError;
    $("ovLocateError").hidden = false;
    return;
  }
  if (AN.sel) { AN.sel = null; anMsg(""); anRender(); drawEdit(); }
  OV.selected = {...r, position:target.position};
  focusRegion(bbox || r.bbox);
  drawSel(); ovSelectionDetails(); ovRoiHighlightSel(false);
}
$("ovroilist").addEventListener("click", e => {
  const row = e.target.closest(".ovroir"); if (!row) return;
  const it = (ROI._shown || [])[+row.dataset.idx];
  ovSelectRoi(row.dataset.oid, {fi:+row.dataset.fi}, it && it.bbox);
});
$("ovrois").addEventListener("toggle", ovRoiRender);
$("ovrf").addEventListener("input", e => { ROI.filter = e.target.value.trim().toLowerCase(); ovRoiRender(); });
$("ovroisort").addEventListener("click", e => {
  const order = ROI.hasScore ? ["score", "area", "name"] : ["area", "name"];
  const cur = order.includes(ovSt.roisort) ? ovSt.roisort : order[0];
  ovSt.roisort = order[(order.indexOf(cur) + 1) % order.length];
  ovSave(); ovRoiRender(); e.target.blur();
});

function anFinishCopyItem(r) {
  if (!r || !Array.isArray(r.polys) || !r.polys.length) return;
  const targetCls = AN.cls || (AN.classes[0] && AN.classes[0].name) || "Tumor";
  const newId = anUid();
  const info = objectInfo(r);
  const split = r.measurement_count ?? info.pairs.length;
  const extra = Object.fromEntries(info.pairs.slice(split));
  const values = Object.fromEntries(info.pairs.slice(0, split));
  const original = anMeasurements({...extra, measurements:values});
  if (original.score == null && info.score != null) values.score = info.score;
  if (original.rank == null && info.rank != null) values.rank = info.rank;
  if (original.area_um2 == null && info.measured > 0) values.area_um2 = info.measured;
  if (r.partial) extra.peek_geometry_edited = true;
  if (Object.keys(values).length) extra.measurements = values;
  anMutate(() => {
    AN.items.push({
      id: newId,
      cls: targetCls,
      color: anColor(targetCls),
      name: r.name || info.name,
      polys: r.polys,
      ...(Object.keys(extra).length ? { extra } : {}),
    });
    AN.sel = newId;
  });
  OV.selected = null; drawSel(); ovSelectionDetails(); ovRoiHighlightSel(false);
  edTab("an"); setPanel(true);
  anMsg("");
}
async function ovCopySelectedToAn() {
  const s = OV.selected, p = OV.image;
  if (!s || !p || (CONF.locked && !AN.dir)) return;
  const key = OV.key || ovStyleKey();
  let r = null;
  try { r = await (await fetch(`/api/ov/item?p=${enc(p)}&s=${key}&oid=${enc(s.oid)}&${itemQuery(s)}&copy=1`)).json(); } catch (e) {}
  if (!r || !Array.isArray(r.polys) || !r.polys.length || OV.image !== p) return;
  if (!AN.dir) {
    AN.wantCopy = r;
    dirPickOpen();
    return;
  }
  anFinishCopyItem(r);
}
// Full 2D affine projection from level-0 image pixels to viewer screen pixels (accounts for
// any zoom, pan, arbitrary rotation and horizontal / vertical flip).
function imgToScreen() {
  const item = osd && osd.world.getItemAt(0);
  if (!item) return null;
  const flip = osd.viewport.getFlip(), W = flip ? osd.viewport.getContainerSize().x : 0;
  const at = (x, y) => { const p = item.imageToViewerElementCoordinates(new OpenSeadragon.Point(x, y)); return [flip ? W - p.x : p.x, p.y]; };
  const [ox, oy] = at(0, 0), [ux, uy] = at(1000, 0), [vx, vy] = at(0, 1000);
  const ax = (ux - ox) / 1000, ay = (uy - oy) / 1000, bx = (vx - ox) / 1000, by = (vy - oy) / 1000;
  const xy = (x, y) => [ox + x * ax + y * bx, oy + x * ay + y * by];
  const str = ([x, y]) => { const [sx, sy] = xy(x, y); return sx.toFixed(1) + "," + sy.toFixed(1); };
  return { xy, str };
}
function drawSel() {
  const svg = $("sel"), s = OV.selected, m = s && imgToScreen();
  if (!m) { svg.innerHTML = ""; return; }
  let d = "", dots = "";
  for (const r of s.rings) {
    if (r.point) { for (const [x, y] of r.pts) { const [sx, sy] = m.xy(x, y); dots += `<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="7"/>`; } continue; }
    d += "M" + r.pts.map(m.str).join("L") + (r.closed ? "Z" : "");
  }
  svg.innerHTML = `<g fill="none" stroke="#ffe14d" stroke-width="2.5" stroke-linejoin="round"><path d="${d}"/>${dots}</g>`;
}

// ─── Single working annotation layer (auto-saved, persistent Undo/Redo, .peek/ storage) ─────
const CLS_COLORS = { tumor: "#e0262b", tumour: "#e0262b", npc: "#e0262b", "not tumor": "#2f7bff", "not tumour": "#2f7bff",
  lymphoid: "#ff9d1c", stroma: "#1fb37a", epithelium: "#18c2e0", necrosis: "#3c3c46" };
const CLS_PAL = ["#e0262b", "#2f7bff", "#1fb37a", "#ff9d1c", "#18c2e0", "#f2d024", "#e84fd0", "#8d6bff", "#9bd13a"];
function normClasses(list) {
  return (list || []).map((c, i) => typeof c === "string"
    ? { name: c, color: CLS_COLORS[c.toLowerCase()] || CLS_PAL[i % CLS_PAL.length] }
    : { name: c.name, color: c.color || CLS_COLORS[(c.name || "").toLowerCase()] || CLS_PAL[i % CLS_PAL.length] });
}
const AN = {
  dir: CONF.outlines || "",
  classes: normClasses(CONF.classes),
  cls: (CONF.classes && CONF.classes[0] && (CONF.classes[0].name || CONF.classes[0])) || "Tumor",
  image: null, file: "", ver: "", shift: [0, 0], hash: null,
  items: [], sel: null, hidden: new Set(),
  show: ovSt.anShow !== undefined ? !!ovSt.anShow : true,
  fill: ovSt.anFill !== undefined ? !!ovSt.anFill : false,
  undo: [], redo: [], rev: 0, savedRev: 0,
  timer: null, saving: null, err: "", conflict: false, loading: false,
  tool: null, wantTool: null, pts: [], drag: null, hover: null, space: false
};
const PC = () => window.polygonClipping;
const anUid = () => (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : "a-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
const anPending = () => !!(AN.image && (AN.savedRev < AN.rev || AN.timer));

function anResetSlide() {
  clearTimeout(AN.timer);
  Object.assign(AN, { image: null, file: "", ver: "", shift: [0, 0], items: [], sel: null, undo: [], redo: [],
    rev: 0, savedRev: 0, timer: null, err: "", conflict: false, loading: false, pts: [], drag: null, hover: null });
  AN.hidden = new Set();
  if (["add", "sub", "split"].includes(AN.tool)) AN.tool = null;
  document.body.classList.toggle("drawing", !!AN.tool);
  drawEdit();
}

function edTab(t) {
  ovSt.tab = t; ovSave();
  document.querySelectorAll(".tabs [data-tab]").forEach(b => pressed(b, b.dataset.tab === t));
  $("pane-ov").style.display = t === "ov" ? "" : "none"; $("pane-an").style.display = t === "an" ? "" : "none";
  anRender();
}
document.querySelector(".tabs").addEventListener("click", e => { const b = e.target.closest("[data-tab]"); if (b) edTab(b.dataset.tab); });

function anColor(cls) {
  if (!cls) return "#ff3c3c";
  const low = cls.toLowerCase();
  const hit = AN.classes.find(c => c.name.toLowerCase() === low);
  if (hit && hit.color) return hit.color;
  if (CLS_COLORS[low]) return CLS_COLORS[low];
  const h = [...cls].reduce((a, ch) => (a * 31 + ch.charCodeAt(0)) >>> 0, 7);
  return CLS_PAL[h % CLS_PAL.length];
}

async function anInit(p) {
  clearTimeout(AN.timer);
  Object.assign(AN, { image: p, file: "", ver: "", shift: [0, 0], items: [], sel: null, undo: [], redo: [],
    rev: 0, savedRev: 0, timer: null, err: "", conflict: false, loading: true, pts: [], drag: null, hover: null });
  AN.hidden = new Set();
  anRender(); drawEdit();
  let r;
  try { r = await (await viewFetch("/api/an/get?p=" + enc(p))).json(); } catch (e) { r = { error: String(e) }; }
  if (AN.image !== p) return;
  AN.loading = false;
  if (r && !r.error) {
    AN.dir = r.dir || "";
    AN.file = r.file || "";
    AN.ver = r.ver || "";
    AN.shift = r.shift || [0, 0];
    if (Array.isArray(r.classes) && r.classes.length) AN.classes = normClasses(r.classes);
    AN.items = Array.isArray(r.items) ? r.items : [];
  }
  if (!AN.cls || !AN.classes.some(c => c.name === AN.cls)) AN.cls = (AN.classes[0] && AN.classes[0].name) || "";
  anRender(); drawEdit();
}

function polyArea(polys) {
  let s = 0;
  for (const poly of polys) poly.forEach((r, i) => {
    let a = 0; for (let j = 0, n = r.length; j < n; j++) { const p = r[j], q = r[(j + 1) % n]; a += p[0] * q[1] - q[0] * p[1]; }
    s += (i ? -1 : 1) * Math.abs(a) / 2;
  });
  return s;
}
function polyBox(polys) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const poly of polys) for (const [x, y] of poly[0] || []) { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }
  return [x0, y0, x1, y1];
}
const anItemArea = it => (it._area !== undefined ? it._area : (it._area = polyArea(it.polys)));
const anItemBox = it => (it._box !== undefined ? it._box : (it._box = polyBox(it.polys)));
const anCleanItems = list => list.map(({ id, cls, color, name, polys, extra }) =>
  extra ? { id, cls, color: color || anColor(cls), name: name || "", polys, extra }
        : { id, cls, color: color || anColor(cls), name: name || "", polys });
const anState = () => JSON.stringify({ items: anCleanItems(AN.items), sel: AN.sel });
function anSnap() { AN.undo.push(anState()); if (AN.undo.length > 100) AN.undo.shift(); AN.redo = []; }
function anMutate(fn) {
  anSnap();
  fn();
  AN.rev++; AN.err = ""; AN.conflict = false;
  const ent = entries.find(x => x.name === current);
  if (ent && AN.dir) ent.ol = AN.items.length ? 1 : 0;
  edChanged();
  anScheduleSave();
}
function anUndo(redo) {
  const from = redo ? AN.redo : AN.undo, to = redo ? AN.undo : AN.redo;
  const s = from.pop(); if (!s) return;
  to.push(anState());
  const o = JSON.parse(s);
  AN.items = o.items; AN.sel = o.sel; AN.pts = [];
  if (["add", "sub", "split"].includes(AN.tool) && !AN.sel) AN.tool = null;
  AN.rev++; AN.err = ""; AN.conflict = false;
  const ent = entries.find(x => x.name === current);
  if (ent && AN.dir) ent.ol = AN.items.length ? 1 : 0;
  OV.selected = null; drawSel(); anMsg(""); edChanged();
  anScheduleSave();
}

function anScheduleSave() {
  clearTimeout(AN.timer); AN.timer = null;
  if (!AN.dir || !AN.image) { anRender(); return; }
  AN.timer = setTimeout(() => anFlushSave(), 450);
  anRender();
}

async function anFlushSave(force = false) {
  clearTimeout(AN.timer); AN.timer = null;
  if (!AN.dir || !AN.image || AN.loading) { anRender(); return; }
  if (AN.saving) { await AN.saving; if (!force && AN.savedRev >= AN.rev) { anRender(); return; } }
  let run;
  AN.saving = run = (async () => {
    anRender();
    while ((AN.savedRev < AN.rev || force) && AN.dir && AN.image && (!AN.conflict || force)) {
      const rev = AN.rev, p = AN.image, useForce = !!force;
      force = false;
      const body = JSON.stringify({ p, ver: AN.ver, force: useForce, shift: AN.shift, items: anCleanItems(AN.items) });
      try {
        const res = await (await viewFetch("/api/an/save", { method: "POST", headers: { "Content-Type": "application/json" }, body })).json();
        if (AN.image !== p) break;
        if (res.conflict) { AN.conflict = true; AN.err = T.anconflict; break; }
        if (!res.ok) throw new Error(res.error || "save failed");
        AN.ver = res.ver || "";
        AN.file = res.file || AN.file;
        AN.savedRev = Math.max(AN.savedRev, rev);
        AN.err = ""; AN.conflict = false;
        const ent = entries.find(x => x.name === current);
        if (ent) ent.ol = res.exists ? 1 : 0;
      } catch (err) {
        if (AN.image === p) AN.err = (err && err.message) || String(err);
        break;
      }
    }
  })();
  try { await run; } finally { if (AN.saving === run) AN.saving = null; anRender(); }
}

async function anSyncProject() {
  try {
    const res = await (await viewFetch("/api/an/project", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ classes: AN.classes }) })).json();
    if (res && Array.isArray(res.classes)) AN.classes = normClasses(res.classes);
  } catch (e) {}
  anRender();
}

function anAddClass(raw) {
  const nm = (raw || "").trim();
  if (!nm) return;
  const ex = AN.classes.find(c => c.name.toLowerCase() === nm.toLowerCase());
  if (ex) { edUseClass(ex.name); return; }
  const col = CLS_COLORS[nm.toLowerCase()] || CLS_PAL[AN.classes.length % CLS_PAL.length];
  AN.classes.push({ name: nm, color: col });
  anSyncProject();
  edUseClass(nm);
}
function anRecolorClass(nm, hex) {
  const c = AN.classes.find(x => x.name === nm);
  if (!c) return;
  c.color = hex;
  let touched = false;
  for (const it of AN.items) if (it.cls === nm && it.color !== hex) { it.color = hex; touched = true; }
  anSyncProject();
  drawEdit();
  if (touched) { AN.rev++; anScheduleSave(); }
}
function anRemoveClass(nm) {
  if (AN.classes.length <= 1) return;
  AN.classes = AN.classes.filter(x => x.name !== nm);
  if (AN.cls === nm) AN.cls = AN.classes[0].name;
  anSyncProject();
}

function anToggleShow(val) {
  AN.show = val === undefined ? !AN.show : !!val;
  if (!AN.show) AN.sel = null;
  ovSt.anShow = AN.show ? 1 : 0; ovSave();
  anRender(); drawEdit();
}
$("anShow").addEventListener("change", e => { anToggleShow(e.target.checked); e.target.blur(); });
$("anFill").addEventListener("change", e => { AN.fill = !!e.target.checked; ovSt.anFill = AN.fill ? 1 : 0; ovSave(); drawEdit(); e.target.blur(); });

function anStatusInfo() {
  if (!AN.dir) return CONF.locked ? { cls: "", text: T.viewonlyshare, short: T.viewonlyshare } : { cls: "", text: T.andirnone, short: T.andirpick };
  if (AN.conflict) return { cls: "err", text: T.anconflict, short: T.anconflict };
  if (AN.err) return { cls: "err", text: T.saveerr + " (" + AN.err + ")", short: T.saveerr };
  if (AN.saving || AN.timer || AN.savedRev < AN.rev) return { cls: "saving", text: T.autosaving + (AN.file ? " · " + AN.file : ""), short: T.autosaving };
  if (!AN.items.length && !AN.ver) return { cls: "", text: T.nofileyet, short: T.autosaved };
  return { cls: "ok", text: T.autosaved + (AN.file ? " · " + AN.file : ""), short: T.autosaved };
}

function anRender() {
  const saving = !!(AN.saving || AN.timer || AN.savedRev < AN.rev);
  $("andirty").textContent = AN.err ? "!" : saving ? "●" : "";
  const achip = $("anchip");
  if (achip) {
    achip.style.display = (AN.items.length || saving || AN.err) ? "" : "none";
    achip.textContent = AN.err ? "!" : saving ? "…" : String(AN.items.length);
  }
  $("andirbtn").hidden = !!CONF.locked;
  $("andirbtn").textContent = AN.dir ? T.andirchange : T.andirpick;
  $("andirpath").textContent = AN.dir ? AN.dir.split(/[\\/]/).filter(Boolean).pop() || AN.dir
    : CONF.locked ? T.viewonlyshare : T.andirnone;
  $("andirpath").title = AN.dir || "";
  const viewOnly = CONF.locked && !AN.dir;
  $("drawbtn").hidden = viewOnly;
  for (const el of document.querySelectorAll("#pane-an .panel-scroll > .antools, #anClasses, #anObjects")) {
    if (el.id !== "anconflictbar") el.hidden = viewOnly;
  }
  const st = anStatusInfo(), stEl = $("anstatus");
  stEl.className = st.cls;
  stEl.title = st.text;
  stEl.textContent = !AN.dir || st.cls === "err" || !st.cls ? "" : st.short;
  $("anerror").hidden = st.cls !== "err";
  $("anerror").textContent = st.cls === "err" ? st.text : "";
  $("anerror").onclick = AN.err && !AN.conflict ? () => anFlushSave() : null;
  $("anconflictbar").style.display = AN.conflict ? "flex" : "none";
  $("anShow").checked = !!AN.show;
  $("anFill").checked = !!AN.fill;
  document.querySelector('#pane-an [data-act="undo"]').disabled = !AN.undo.length;
  document.querySelector('#pane-an [data-act="redo"]').disabled = !AN.redo.length;

  const counts = new Map();
  for (const it of AN.items) counts.set(it.cls, (counts.get(it.cls) || 0) + 1);
  $("anClassCount").textContent = AN.classes.length || "";
  $("anclslist").innerHTML = AN.classes.map((c, i) => `<div class="anclsr${c.name === AN.cls ? " on" : ""}" data-pickcls="${esc(c.name)}" title="${esc(T.clskeys)}">
    ${i < 9 ? `<kbd>${i + 1}</kbd>` : `<kbd>·</kbd>`}
    <input type="color" data-ancol="${esc(c.name)}" value="${esc(c.color || anColor(c.name))}">
    <span class="cn" title="${esc(c.name)}">${objectTitle(parseCaption(c.name))}</span>
    <span class="cc">${counts.get(c.name) || 0}</span>
    ${!CONF.locked && AN.classes.length > 1 ? `<button class="xcls" data-delcls="${esc(c.name)}" title="${esc(T.delcls)}">×</button>` : ""}
  </div>`).join("");

  const visCount = AN.items.filter(it => !AN.hidden.has(it.id)).length;
  $("ancount").textContent = AN.items.length ? `${visCount}/${AN.items.length}` : "";
  const metrics = AN.items.map(it => objectInfo(it, true));
  const showScores = metrics.some(m => m.score != null);
  $("anlist").innerHTML = AN.items.length ? metricHead(metrics) + AN.items.map((it, i) => {
    const label = esc(it.name || it.cls || T.unclassified);
    const col = it.color || anColor(it.cls);
    return `<div class="anr${it.id === AN.sel ? " on" : ""}" data-k="${esc(it.id)}">
      <input type="checkbox" data-vis="${esc(it.id)}" aria-label="${T.visibility} · ${label}" ${AN.hidden.has(it.id) ? "" : "checked"}>
      <span class="sw" style="background:${esc(col)}"></span>
      <button class="locate" aria-current="${it.id === AN.sel}" title="${T.locate} · ${label}" aria-label="${T.locate} · ${label}">
        ${metricRow(metrics[i], showScores)}${icon("locate")}
      </button></div>`;
  }).join("") : `<div class="empty">${icon("pen")}${T.annone}</div>`;
  renderSelection($("ansel"), AN.items.find(it => it.id === AN.sel), true);
  barRender(st);
}

function barRender(st) {
  st = st || anStatusInfo();
  const selItem = AN.items.find(it => it.id === AN.sel);
  document.querySelectorAll("#dbar [data-tool]").forEach(b => {
    const t = b.dataset.tool || null;
    pressed(b, t === AN.tool);
    b.disabled = ["add", "sub", "split"].includes(t) && !selItem;
  });
  document.querySelector('#dbar [data-act="del"]').disabled = !selItem;
  document.querySelector('#dbar [data-act="undo"]').disabled = !AN.undo.length;
  document.querySelector('#dbar [data-act="redo"]').disabled = !AN.redo.length;
  const sv = $("dsave");
  sv.textContent = st.short;
  sv.className = st.cls || (!AN.dir ? "saving" : "ok");
  sv.disabled = false;
  $("dcls").innerHTML = AN.classes.map((c, i) => `<button class="${c.name === AN.cls ? "on" : ""}" data-cls="${esc(c.name)}" title="${esc(T.clskeys)}">
    ${i < 9 ? `<kbd>${i + 1}</kbd>` : ""}<span class="sw" style="background:${esc(c.color || anColor(c.name))}"></span>${objectTitle(parseCaption(c.name))}</button>`).join("");
  $("dhint").textContent = $("anmsg").textContent;
  pressed($("drawbtn"), document.body.classList.contains("annot"));
}

function edBar(open) {
  if (CONF.locked && !AN.dir) return;
  open = open === undefined ? !document.body.classList.contains("annot") : open;
  document.body.classList.toggle("annot", open);
  if (!open) { AN.tool = null; AN.pts = []; $("dbar").classList.remove("adding"); }
  edChanged();
}
function edSetTool(t) {
  t = t || null;
  if (t && !PC()) { anMsg(T.needlib); return; }
  if (t && !AN.dir) { if (CONF.locked) return; AN.wantTool = t; dirPickOpen(); return; }
  if (["add", "sub", "split"].includes(t) && !AN.sel) { anMsg(T.dnosel); return; }
  AN.tool = t; AN.pts = []; AN.drag = null; anMsg(""); edChanged();
}
function anMsg(t) { $("anmsg").textContent = t || ""; barRender(); }
function edChanged() {
  document.body.classList.toggle("drawing", !!AN.tool);
  anRender(); drawEdit();
}

$("anlist").addEventListener("click", e => {
  const v = e.target.dataset.vis;
  if (v !== undefined) { AN.hidden[e.target.checked ? "delete" : "add"](v); if (AN.sel === v && !e.target.checked) AN.sel = null; edChanged(); return; }
  const row = e.target.closest(".anr"); if (!row) return;
  anSelect(row.dataset.k, true);
});
$("anclslist").addEventListener("click", e => {
  if (e.target.tagName === "INPUT") return;
  const del = e.target.closest("[data-delcls]");
  if (del) { e.stopPropagation(); anRemoveClass(del.dataset.delcls); return; }
  const row = e.target.closest("[data-pickcls]");
  if (row) edUseClass(row.dataset.pickcls);
});
$("anclslist").addEventListener("change", e => {
  if (e.target.dataset.ancol) { anRecolorClass(e.target.dataset.ancol, e.target.value); e.target.blur(); }
});
$("annewcls").addEventListener("keydown", e => {
  if (e.isComposing) return;
  if (e.key === "Enter") { anAddClass(e.target.value); e.target.value = ""; e.target.blur(); }
  else if (e.key === "Escape") { e.target.value = ""; e.target.blur(); toggleInspectorControl($("newClassToggle"), false); }
  e.stopPropagation();
});

function anSelect(id, zoom) {
  cancelPick();
  AN.sel = id; OV.selected = null; drawSel(); ovSelectionDetails(); ovRoiHighlightSel(false); anMsg(""); anRender(); drawEdit();
  const it = AN.items.find(x => x.id === id);
  if (zoom && it) focusRegion(anItemBox(it));
}

$("dadd").addEventListener("click", () => { $("dbar").classList.add("adding"); $("dnew").value = ""; $("dnew").focus(); });
$("dnew").addEventListener("keydown", e => {
  if (e.isComposing) return;
  if (e.key === "Enter") {
    anAddClass(e.target.value);
    $("dbar").classList.remove("adding"); e.target.blur();
  } else if (e.key === "Escape") { $("dbar").classList.remove("adding"); e.target.blur(); }
  e.stopPropagation();
});
$("dnew").addEventListener("blur", () => setTimeout(() => $("dbar").classList.remove("adding"), 150));

async function edAct(e) {
  const b = e.target.closest("button"); if (!b || b.disabled) return;
  if (b.dataset.cls !== undefined) { edUseClass(b.dataset.cls); b.blur(); return; }
  if (b.dataset.tool !== undefined) { edSetTool(b.dataset.tool); b.blur(); return; }
  const a = b.dataset.act;
  if (a === "del") edDelete();
  else if (a === "bar") edBar(true);
  else if (a === "close") edBar(false);
  else if (a === "redo") anUndo(true);
  else if (a === "undo") anUndo(false);
  else if (a === "pickdir") dirPickOpen();
  else if (a === "addcls2") { anAddClass($("annewcls").value); $("annewcls").value = ""; }
  else if (a === "forcesave") anFlushSave(true);
  else if (a === "reload") { if (AN.image) anInit(AN.image); }
  else if (a === "save") { if (!AN.dir) dirPickOpen(); else if (AN.conflict) { edTab("an"); setPanel(true); } else anFlushSave(); }
  else if (a === "vall" || a === "vnone") {
    if (a === "vall") { AN.hidden.clear(); if (!AN.show) anToggleShow(true); }
    else AN.items.forEach(it => AN.hidden.add(it.id));
    edChanged();
  }
  b.blur();
}
$("pane-an").addEventListener("click", edAct);
$("dbar").addEventListener("click", edAct);

function edUseClass(cls) {
  AN.cls = cls;
  const it = AN.sel && AN.items.find(x => x.id === AN.sel);
  if (it) {
    const col = anColor(cls);
    if (it.cls !== cls || it.color !== col) {
      anMutate(() => { it.cls = cls; it.color = col; });
      return;
    }
  } else if (OV.selected) {
    anMsg(T.rohint);
  }
  anRender();
}
function edDelete() {
  if (!AN.sel) return;
  const id = AN.sel;
  anMutate(() => {
    AN.items = AN.items.filter(x => x.id !== id);
    AN.sel = null;
    if (["add", "sub", "split"].includes(AN.tool)) AN.tool = null;
  });
}

// ── choosing / creating the external annotations folder
let dpkCur = "";
$("dirpick").addEventListener("cancel", () => { AN.wantTool = null; });
async function dirPickOpen(p) {
  if (CONF.locked) return;
  if (!$("dirpick").open) $("dirpick").showModal();
  dpkCur = "";
  $("dpkmk").value = "";
  $("dpklist").innerHTML = `<div class="empty">${T.loading}</div>`;
  let r;
  try { r = await (await viewFetch("/api/an/dirs?p=" + enc(p !== undefined ? p : (AN.dir || "")))).json(); } catch (e) { r = { error: String(e) }; }
  if (r.error) { $("dpklist").innerHTML = `<div class="empty err">${esc(r.error)}</div>`; return; }
  dpkCur = r.path;
  $("dpkpath").textContent = r.path + (r.geojson ? ` (${r.geojson} GeoJSON)` : "");
  $("dpksug").innerHTML = (r.suggestions || []).map(s =>
    `<button onclick="anSetDir(${esc(JSON.stringify(s.path))},true)" class="outline">★ ${T.andirrec}${esc(s.label)}</button>`
  ).join("");
  const up = r.parent ? `<button onclick="dirPickOpen(${esc(JSON.stringify(r.parent))})">${icon("up")} ${T.up}</button>` : "";
  $("dpklist").innerHTML = up + (r.dirs || []).map(d => {
    const badge = (d.peek ? "★ Peek" : "") + (d.geojson ? (d.peek ? " · " : "") + d.geojson + " GeoJSON" : "");
    return `<button onclick="dirPickOpen(${esc(JSON.stringify(d.path))})">${icon("files")} ${esc(d.name)}${badge ? `<span class="sub">${esc(badge)}</span>` : ""}</button>`;
  }).join("");
}
function dirPickClose() { $("dirpick").close(); AN.wantTool = null; AN.wantCopy = null; }
function dirPickUse() { if (dpkCur) anSetDir(dpkCur, true); }
function dirPickMk() {
  const nm = $("dpkmk").value.trim().replace(/^[\\/]+|[\\/]+$/g, "");
  if (!nm || !dpkCur) return;
  anSetDir(dpkCur.replace(/[\\/]+$/, "") + "/" + nm, true);
}
$("dpkmk").addEventListener("keydown", e => {
  if (e.isComposing) return;
  if (e.key === "Enter") dirPickMk();
  else if (e.key === "Escape") dirPickClose();
  e.stopPropagation();
});
async function anSetDir(path, mkdir) {
  const wt = AN.wantTool, wc = AN.wantCopy;
  if (AN.dir && anPending()) {
    await anFlushSave();
    if (anPending()) return;
  }
  let r;
  try {
    r = await (await viewFetch("/api/an/dir", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dir: path, mkdir: !!mkdir }) })).json();
  } catch (e) { r = { error: String(e) }; }
  if (!r || !r.ok) { anMsg((r && r.error) || "failed"); return; }
  AN.dir = r.dir;
  if (Array.isArray(r.classes) && r.classes.length) AN.classes = normClasses(r.classes);
  if (!AN.cls || !AN.classes.some(c => c.name === AN.cls)) AN.cls = (AN.classes[0] && AN.classes[0].name) || "";
  $("dirpick").close();
  AN.wantTool = null; AN.wantCopy = null;
  if (AN.image) {
    if (AN.items.length && AN.savedRev < AN.rev) await anFlushSave();
    else await anInit(AN.image);
  }
  listed = null;
  if (wc) anFinishCopyItem(wc);
  else if (wt) { edBar(true); edSetTool(wt); }
  else anRender();
}

// ── drawing on the image (always stored in unrotated, unflipped level-0 image pixels)
function canvasPoint(event) {
  const p = event.changedTouches?.[0] || event, r = osd.canvas.getBoundingClientRect();
  return { x: p.clientX - r.left, y: p.clientY - r.top };
}
function edPoint(pos) {
  const x = osd.viewport.getFlip() ? osd.viewport.getContainerSize().x - pos.x : pos.x;
  const p = osd.world.getItemAt(0).viewerElementToImageCoordinates(new OpenSeadragon.Point(x, pos.y));
  return [p.x, p.y];
}
function edZoom() { const it = osd.world.getItemAt(0); return it.viewportToImageZoom(osd.viewport.getZoom(true)); }
function edInstall() {
  osd.addHandler("canvas-press", e => {
    if (!AN.tool) return;
    const pan = AN.tool === "poly" || AN.space;
    if (!pan) e.preventDefaultAction = true;
    AN.drag = { start: e.position, pts: pan ? [] : [edPoint(e.position)], moved: false, pan };
  });
  osd.addHandler("canvas-drag", e => {
    if (!AN.tool) return;
    const d = AN.drag; if (!d) return;
    if (e.position.distanceTo(d.start) > 6) d.moved = true;
    if (d.pan) return;                                   // polygon or Space+drag: dragging moves the image
    e.preventDefaultAction = true;
    const last = d.pts[d.pts.length - 1], p = edPoint(e.position), z = edZoom();
    if (Math.hypot((p[0] - last[0]) * z, (p[1] - last[1]) * z) >= 3) d.pts.push(p);
    drawEdit();
  });
  osd.addHandler("canvas-release", e => {
    if (!AN.tool) return;
    const d = AN.drag; AN.drag = null; if (!d) return;
    if (d.pan) { if (d.moved || AN.space) return; }
    else e.preventDefaultAction = true;
    if (d.moved) { AN.pts = AN.pts.concat(d.pts); edFinish(); }
    else if (AN.tool !== "free") {
      const p = edPoint(e.position), z = edZoom(), last = AN.pts[AN.pts.length - 1];
      if (AN.pts.length >= 3 && AN.tool !== "split" && Math.hypot((p[0] - AN.pts[0][0]) * z, (p[1] - AN.pts[0][1]) * z) <= 8) { edFinish(); return; }
      if (!last || Math.hypot((p[0] - last[0]) * z, (p[1] - last[1]) * z) > 3) AN.pts.push(p);   // a double-click adds one point
      drawEdit();
    }
  });
  osd.addHandler("canvas-double-click", e => {
    if (AN.tool) { e.preventDefaultAction = true; edFinish(); }
    else if (osd.viewport.getFlip()) e.position.x = osd.viewport.getContainerSize().x - e.position.x;
  });
  $("osd").addEventListener("dblclick", e => { if (AN.tool && AN.pts.length) { e.preventDefault(); edFinish(); } });
  osd.addHandler("canvas-click", e => { if (AN.tool) e.preventDefaultAction = true; });
  osd.addHandler("update-viewport", drawEdit);
  $("osd").addEventListener("mousemove", e => {
    if (!AN.tool || !AN.pts.length) return;
    AN.hover = edPoint(canvasPoint(e)); drawEdit();
  });
}
const closeRing = r => (r.length && (r[0][0] !== r[r.length - 1][0] || r[0][1] !== r[r.length - 1][1])) ? r.concat([r[0]]) : r;
const roundPolys = ps => ps.map(poly => poly.map(r => r.map(([x, y]) => [Math.round(x * 100) / 100, Math.round(y * 100) / 100])));
function stripOf(line, w) {
  const quads = [];
  for (let i = 1; i < line.length; i++) {
    const [ax, ay] = line[i - 1], [bx, by] = line[i], l = Math.hypot(bx - ax, by - ay); if (!l) continue;
    const ex = (bx - ax) / l * w, ey = (by - ay) / l * w, nx = -ey / 2, ny = ex / 2;
    quads.push([[[ax - ex + nx, ay - ey + ny], [bx + ex + nx, by + ey + ny], [bx + ex - nx, by + ey - ny], [ax - ex - nx, ay - ey - ny], [ax - ex + nx, ay - ey + ny]]]);
  }
  return quads.length > 1 ? PC().union(...quads) : quads;
}
function edFinish() {
  const tool = AN.tool, pts = AN.pts; AN.pts = []; AN.hover = null;
  const need = tool === "split" ? 2 : 3;
  if (pts.length < need) { drawEdit(); return; }
  const pc = PC(); if (!pc) { anMsg(T.needlib); return; }
  anMsg("");
  try {
    if (tool === "poly" || tool === "free") {
      const polys = roundPolys(pc.union([[closeRing(pts)]]));
      if (!polys.length) { drawEdit(); return; }
      const cls = AN.cls, color = anColor(cls);
      const item = { id: anUid(), cls, color, name: "", polys };
      anMutate(() => { AN.items.push(item); AN.sel = item.id; });
    } else {
      const idx = AN.items.findIndex(x => x.id === AN.sel);
      if (idx < 0) { drawEdit(); return; }
      const cur = AN.items[idx];
      let res;
      if (tool === "add") res = pc.union(cur.polys, [[closeRing(pts)]]);
      else if (tool === "sub") res = pc.difference(cur.polys, [[closeRing(pts)]]);
      else res = pc.difference(cur.polys, stripOf(pts, Math.max(0.5, 1.5 / edZoom())));
      res = roundPolys(res);
      if (tool === "split" && res.length < 2) { anMsg(T.splitmiss); drawEdit(); return; }
      let pieces = [res];
      if (tool === "split") pieces = res.map(p => [p]).sort((a, b) => polyArea(b) - polyArea(a));
      const keep = pieces[0];
      anMutate(() => {
        if (!keep.length) {
          AN.items.splice(idx, 1);
          AN.sel = null;
          anMsg(T.emptyres);
        } else {
          const labeledArea = parseCaption(cur.name).area || parseCaption(cur.cls).area;
          if (labeledArea || anMeasurements(cur.extra).area_um2 != null)
            cur.extra = {...cur.extra, peek_geometry_edited:true};
          cur.polys = keep;
          delete cur._area; delete cur._box;
          const extras = pieces.slice(1).map(p => ({
            id:anUid(), cls:cur.cls, color:cur.color || anColor(cur.cls), name:cur.name || "", polys:p,
            ...(labeledArea ? {extra:{peek_geometry_edited:true}} : {})
          }));
          if (extras.length) AN.items.splice(idx + 1, 0, ...extras);
        }
        if (["add", "sub", "split"].includes(AN.tool) && !AN.sel) AN.tool = null;
      });
    }
  } finally {
    OV.selected = null; drawSel(); drawEdit();
  }
}

function edPath(polys, m) {
  let d = "";
  for (const poly of polys) for (const r of poly) d += "M" + r.map(m.str).join("L") + "Z";
  return d;
}
function drawEdit() {
  const svg = $("edit"), m = imgToScreen();
  if (!m) { svg.innerHTML = ""; return; }
  const fillOp = AN.fill ? 0.22 : 0;
  let h = "";
  if (AN.show) {
    for (const it of AN.items) {
      if (AN.hidden.has(it.id) || !it.polys) continue;
      const col = it.color || anColor(it.cls);
      h += `<path d="${edPath(it.polys, m)}" fill="${col}" fill-opacity="${fillOp}" stroke="${col}" stroke-width="2.2" stroke-linejoin="round" fill-rule="evenodd"/>`;
    }
  }
  if (AN.sel) {
    const sel = AN.items.find(x => x.id === AN.sel);
    if (sel && sel.polys) h += `<path d="${edPath(sel.polys, m)}" fill="none" stroke="#ffe14d" stroke-width="2.6" stroke-linejoin="round" fill-rule="evenodd"/>`;
  }
  const pts = AN.pts.concat(AN.drag && AN.drag.moved ? AN.drag.pts : []);
  if (AN.tool && pts.length) {
    const col = AN.tool === "sub" ? "#ff6b8b" : AN.tool === "add" ? "#7dffb0" : AN.tool === "split" ? "#ff9fd2" : anColor(AN.cls);
    const all = pts.concat(AN.hover && !(AN.drag && AN.drag.moved) ? [AN.hover] : []);
    const d = "M" + all.map(m.str).join("L") + (AN.tool === "split" ? "" : "Z");
    h += `<path d="${d}" fill="${AN.tool === "split" ? "none" : col}" fill-opacity=".15" stroke="${col}" stroke-width="2" stroke-dasharray="6 4"/>`;
    AN.pts.forEach(([x, y], idx) => { const [sx, sy] = m.xy(x, y); h += `<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="${!idx && AN.pts.length >= 3 && AN.tool !== "split" ? 5 : 3.5}" fill="${col}"/>`; });
  }
  svg.innerHTML = h;
}

function ptInRing(pt, r) {
  let c = false;
  for (let i = 0, j = r.length - 1; i < r.length; j = i++) {
    const xi = r[i][0], yi = r[i][1], xj = r[j][0], yj = r[j][1];
    if ((yi > pt[1]) !== (yj > pt[1]) && pt[0] < (xj - xi) * (pt[1] - yi) / (yj - yi) + xi) c = !c;
  }
  return c;
}
function ptRingDist(pt, r) {
  let best = Infinity;
  for (let i = 0, j = r.length - 1; i < r.length; j = i++) {
    const ax = r[j][0], ay = r[j][1], bx = r[i][0] - ax, by = r[i][1] - ay, d2 = bx * bx + by * by;
    const t = d2 > 1e-12 ? Math.max(0, Math.min(1, ((pt[0] - ax) * bx + (pt[1] - ay) * by) / d2)) : 0;
    best = Math.min(best, Math.hypot(ax + bx * t - pt[0], ay + by * t - pt[1]));
  }
  return best;
}
function anHit(pt, tol = 0) {
  if (!AN.show) return null;
  let bestIn = null, bestEdge = null;
  for (const it of AN.items) {
    if (AN.hidden.has(it.id) || !it.polys || !it.polys.length) continue;
    const [x0, y0, x1, y1] = anItemBox(it);
    if (pt[0] < x0 - tol || pt[0] > x1 + tol || pt[1] < y0 - tol || pt[1] > y1 + tol) continue;
    let inside = false, edge = Infinity;
    for (const poly of it.polys) {
      if (!poly.length) continue;
      let inP = ptInRing(pt, poly[0]);
      if (inP) { for (let h = 1; h < poly.length; h++) if (ptInRing(pt, poly[h])) { inP = false; break; } }
      if (inP) inside = true;
      if (!inside && tol > 0) for (const r of poly) edge = Math.min(edge, ptRingDist(pt, r));
    }
    const ar = anItemArea(it);
    if (inside) { if (!bestIn || ar < bestIn.ar) bestIn = { id: it.id, ar }; }
    else if (edge <= tol) { if (!bestEdge || edge < bestEdge.edge) bestEdge = { id: it.id, edge }; }
  }
  return (bestIn && bestIn.id) || (bestEdge && bestEdge.id) || null;
}

window.addEventListener("beforeunload", e => {
  if (!anPending()) return;
  if (AN.dir && AN.image && !AN.conflict && navigator.sendBeacon) {
    const body = JSON.stringify({ p: AN.image, ver: AN.ver, force: false, shift: AN.shift, items: anCleanItems(AN.items) });
    const url = desktopView ? "/api/an/save?w=" + viewWindow : "/api/an/save";
    if (navigator.sendBeacon(url, new Blob([body], { type: "application/json" }))) return;
  }
  e.preventDefault(); e.returnValue = "";
});

function edKeyDown(e) {                   // true when the key was handled by working annotation tools
  if (!current || ["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName)) return false;
  if (CONF.locked && !AN.dir) return false;
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); anUndo(e.shiftKey); return true; }
  if (e.ctrlKey && e.key.toLowerCase() === "y") { e.preventDefault(); anUndo(true); return true; }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); if (!AN.dir) dirPickOpen(); else anFlushSave(); return true; }
  if (e.metaKey || e.ctrlKey || e.altKey) return false;
  if (AN.tool) {
    if (e.key === "Escape") { if (AN.pts.length) AN.pts = []; else AN.tool = null; edChanged(); return true; }
    if (e.key === "Enter") { edFinish(); return true; }
    if (e.key === "Backspace" && AN.pts.length) { AN.pts.pop(); drawEdit(); return true; }
  }
  if (e.key === "e") { edBar(); return true; }
  const bar = document.body.classList.contains("annot");
  if (bar && e.key === "m") { edSetTool(null); return true; }
  if (bar && e.key === "p") { edSetTool("poly"); return true; }
  if (bar && e.key === "l") { edSetTool("free"); return true; }
  if (/^[1-9]$/.test(e.key) && AN.classes[+e.key - 1] !== undefined) { edUseClass(AN.classes[+e.key - 1].name); return true; }
  if (AN.sel && (e.key === "Delete" || e.key === "Backspace")) { edDelete(); return true; }
  if (AN.sel && e.key === "Escape") { AN.sel = null; anMsg(""); anRender(); drawEdit(); return true; }
  return false;
}
initBrowser();
edTab(ovSt.tab || (CONF.outlines ? "an" : "ov"));
ovPanelRender();
route();
</script></body></html>""".replace("__LOGO__", LOGO_SVG).replace("__ICON__", urllib.parse.quote(LOGO_SVG))


# ─── Desktop App Hub & Pure-Stdlib Native Icon Generator ────────────────────────────
HUB_PICK_PY = (
    'PY=$PEEK_PY; if [ -z "$PY" ]; then best=-1; '
    'for p in "$HOME/.local/share/peek/venv/bin/python" "$HOME"/miniconda3/envs/*/bin/python "$HOME"/anaconda3/envs/*/bin/python '
    '"$HOME"/miniforge3/envs/*/bin/python "$HOME"/mambaforge/envs/*/bin/python '
    '"$HOME/miniconda3/bin/python3" "$HOME/anaconda3/bin/python3" '
    '"$HOME/miniforge3/bin/python3" "$HOME/mambaforge/bin/python3" '
    '/opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3)"; do '
    '[ -x "$p" ] || continue; '
    'sc=$("$p" -c "import importlib.util as u; f=u.find_spec; '
    'print((f(\\"PIL\\") is not None) * (1 + 4*(f(\\"tifffile\\") is not None and f(\\"zarr\\") is not None and f(\\"numpy\\") is not None) '
    '+ 2*(f(\\"openslide\\") is not None)))" 2>/dev/null) || continue; '
    '[ "$sc" -gt "$best" ] && { best=$sc; PY=$p; }; [ "$sc" -ge 7 ] && break; done; fi; '
    '[ -n "$PY" ] || { echo "DUSK_VIEW_ERROR no python3 found"; exit 2; }'
)
HUB_REMOTE_LOOP = 'exec sh -c \'while IFS= read -r PEEK_CMD; do eval "$PEEK_CMD"; done\''
HUB_REMOTE_ONE = 'exec sh -c \'read -r l; eval "$l"\''
HUB_BOOT = (
    'import sys,os,base64,threading as t;c=sys.stdin.readline();'
    't.Thread(target=lambda:(sys.stdin.read(),os._exit(0)),daemon=True).start();'
    'exec(compile(base64.b64decode(c),"peek_server","exec"))'
)
HUB_SHARE_BOOT = (
    'import sys,os,base64,subprocess as sp;'
    'j=sys.stdin.readline().strip();b=sys.stdin.readline().strip();'
    'd=os.environ.get("PEEK_CONFIG_DIR") or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),"peek");'
    'os.makedirs(d,mode=0o700,exist_ok=True);'
    'p=os.path.join(d,"peek_share_server.py");t=p+"."+str(os.getpid())+".tmp";'
    'fd=os.open(t,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600);'
    'os.write(fd,base64.b64decode(b));os.close(fd);os.replace(t,p);'
    'sys.exit(sp.call([sys.executable,"-u",p,"--share-ctl",sys.argv[1],"--share-json",j]))'
)
HUB_LS_BODY = (
    # Each request runs in a subshell. A failed lookup must end only this
    # request, never change directories to HOME or create an unrelated folder.
    'fail() { printf "ERR\\t%s\\nEND\\n" "$1"; exit 0; }; unset CDPATH; '
    'case "$d" in "~") d=$HOME;; "~/"*) d="$HOME/${d#??}";; /*) ;; *) d="./$d";; esac; '
    '[ -e "$d" ] || fail ENOENT; [ -d "$d" ] || fail ENOTDIR; '
    'cd "$d" 2>/dev/null || fail EACCES; '
    'if [ -n "$mk" ]; then mkdir -p "./$mk" 2>/dev/null || fail EMKDIR; '
    'cd "./$mk" 2>/dev/null || fail EACCES; fi; '
    '[ -r . ] && [ -x . ] || fail EACCES; '
    'p=$(pwd -L) || fail EACCES; printf "PWD\\t%s\\n" "$p"; ni=0; ng=0; '
    'for f in *; do [ -f "$f" ] || continue; case "$f" in '
    '*.geojson|*.GEOJSON|*.geo.json) ng=$((ng+1));; '
    '*.svs|*.SVS|*.ndpi|*.NDPI|*.mrxs|*.MRXS|*.scn|*.SCN|*.bif|*.BIF|*.vms|*.VMS|*.vmu|*.VMU|*.dcm|*.DCM|'
    '*.btf|*.BTF|*.tif|*.TIF|*.tiff|*.TIFF|*.png|*.PNG|*.jpg|*.JPG|*.jpeg|*.JPEG|*.bmp|*.BMP|*.webp|*.WEBP|*.gif|*.GIF) ni=$((ni+1));; '
    'esac; done; printf "CNT\\t%d\\t%d\\n" "$ni" "$ng"; '
    'for s in */; do [ -d "$s" ] && printf "DIR\\t%s\\n" "${s%/}"; done; '
    'for r in /data /media /mnt /scratch /share; do [ -d "$r" ] && printf "JMP\\t%s\\n" "$r"; done; '
    'printf "END\\n"'
)
HUB_PACKAGES = "pillow numpy tifffile imagecodecs zarr openslide-python openslide-bin"
# Run the same installer locally and on the far end of the SSH pipe.
HUB_INSTALL = """
import os, sys, sysconfig, subprocess
from pathlib import Path
py = sys.executable
in_env = sys.prefix != sys.base_prefix or hasattr(sys, 'real_prefix')
if not in_env and (Path(sysconfig.get_path('stdlib')) / 'EXTERNALLY-MANAGED').is_file():
    win = os.name == 'nt'
    root = Path(os.environ['LOCALAPPDATA']) / 'Peek' / 'venv' if win else Path.home() / '.local/share/peek/venv'
    if subprocess.call([py, '-m', 'venv', str(root)]):
        sys.exit('Could not create the Peek environment. On Debian/Ubuntu install python3-venv and retry.')
    py = str(root / ('Scripts/python.exe' if win else 'bin/python'))
    in_env = True
print('->', py, flush=True)
flags = [] if in_env else ['--user']
sys.exit(subprocess.call([py, '-m', 'pip', 'install', '--upgrade'] + flags + sys.argv[1:]))
"""



def make_app_icons(out_dir):
    """Export the same icons used by the standalone packages."""
    here = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(out_dir, exist_ok=True)
    for name in ("peek.png", "peek.icns", "peek.ico"):
        src = os.path.join(here, name)
        dst = os.path.join(out_dir, "Peek.icns" if name == "peek.icns" else name)
        if os.path.isfile(src) and os.path.realpath(src) != os.path.realpath(dst):
            shutil.copyfile(src, dst)


def _sh_q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def _free_tcp_port():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _hub_conf_dir():
    if os.environ.get("PEEK_CONFIG_DIR"):
        return os.environ["PEEK_CONFIG_DIR"]
    if os.name == "nt" and os.environ.get("APPDATA"):
        return os.path.join(os.environ["APPDATA"], "peek")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(xdg, "peek")


def _hub_read_sessions(conf_dir):
    p = os.path.join(conf_dir, "sessions.tsv")
    if not os.path.isfile(p):
        return []
    out = []
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                parts = line.split("\t", 3)
                if len(parts) >= 2 and parts[1]:
                    try:
                        ts = int(parts[0])
                    except ValueError:
                        ts = 0
                    out.append({
                        "ts": ts,
                        "target": parts[1],
                        "ann": parts[2] if len(parts) >= 3 else "",
                        "classes": parts[3] if len(parts) >= 4 else "",
                    })
    except OSError:
        pass
    return out


def _hub_write_sessions(conf_dir, rows):
    os.makedirs(conf_dir, exist_ok=True)
    p = os.path.join(conf_dir, "sessions.tsv")
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows[:50]:
            f.write(f"{int(r.get('ts') or 0)}\t{r['target']}\t{r.get('ann') or ''}\t{r.get('classes') or ''}\n")
    os.replace(tmp, p)


def _hub_save_session(conf_dir, tgt, ann, cls):
    if not tgt:
        return
    ct = tgt.replace("\t", " ")
    ca = (ann or "").replace("\t", " ")
    cc = (cls or "").replace("\t", " ")
    now = int(time.time())
    keep = [r for r in _hub_read_sessions(conf_dir) if not (r["target"] == ct and r["ann"] == ca)]
    _hub_write_sessions(conf_dir, [{"ts": now, "target": ct, "ann": ca, "classes": cc}] + keep)


def _hub_load_pinned(conf_dir):
    p = os.path.join(conf_dir, "pinned.tsv")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline().rstrip("\r\n")
        if not first:
            return None
        parts = first.split("\t", 2)
        if not parts[0]:
            return None
        return {
            "target": parts[0],
            "ann": parts[1] if len(parts) >= 2 else "",
            "classes": parts[2] if len(parts) >= 3 else "",
        }
    except OSError:
        return None


def _hub_save_pinned(conf_dir, tgt, ann, cls):
    os.makedirs(conf_dir, exist_ok=True)
    p = os.path.join(conf_dir, "pinned.tsv")
    with open(p, "w", encoding="utf-8") as f:
        f.write(f"{tgt.replace(chr(9), ' ')}\t{(ann or '').replace(chr(9), ' ')}\t{(cls or '').replace(chr(9), ' ')}\n")


def _hub_ssh_configs():
    import glob
    cands = []
    if os.environ.get("PEEK_SSH_CONFIG"):
        cands.append(os.environ["PEEK_SSH_CONFIG"])
    else:
        cands.append(os.path.expanduser("~/.ssh/config"))
        if os.name == "nt" and os.environ.get("ProgramData"):
            cands.append(os.path.join(os.environ["ProgramData"], "ssh", "ssh_config"))

    files, seen_files = [], set()
    # Follow nested Include directives, including cycles, once per file.
    for c in cands:
        if not c or not os.path.isfile(c):
            continue
        rc = os.path.realpath(c)
        if rc.lower() in seen_files:
            continue
        seen_files.add(rc.lower())
        files.append(rc)
        sdir = os.path.dirname(rc)
        try:
            with open(rc, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = re.sub(r"\s*#.*$", "", raw.lstrip("\ufeff")).strip()
                    m = re.match(r"(?i)^include(?:\s*=\s*|\s+)(.+)$", line)
                    if m:
                        for tok in m.group(1).split():
                            t = tok.strip('"')
                            if not t:
                                continue
                            pat = os.path.expanduser(t) if t.startswith("~") else (t if os.path.isabs(t) else os.path.join(sdir, t))
                            for inc in sorted(glob.glob(pat)):
                                if os.path.isfile(inc):
                                    ri = os.path.realpath(inc)
                                    if ri.lower() not in seen_files:
                                        cands.append(ri)
        except OSError:
            pass

    return files


def _hub_discover_ssh_hosts():
    git_skip = {"github.com", "ssh.github.com", "gitlab.com", "bitbucket.org", "gitee.com", "vs-ssh.visualstudio.com"}
    files = _hub_ssh_configs()
    out, seen, known_ips = [], set(), set()
    for fp in files:
        cur_aliases, hn, usr = [], "", ""
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                lines = list(f) + ["Host __PEEK_EOF__"]
        except OSError:
            continue
        for raw in lines:
            l = re.sub(r"\s*#.*$", "", raw.lstrip("\ufeff")).strip()
            if not l:
                continue
            m = re.match(r"^([A-Za-z0-9_-]+)(?:\s*=\s*|\s+)(.+)$", l)
            if not m:
                continue
            k, v = m.group(1).lower(), m.group(2).strip().strip('"')
            if k == "host":
                if cur_aliases:
                    det = f"{usr}@{hn}" if (usr and hn) else (hn or usr)
                    if hn:
                        known_ips.add(hn.lower())
                    if usr and hn:
                        seen.add(f"{usr.lower()}@{hn.lower()}")
                    for a in cur_aliases:
                        al = a.lower()
                        if al not in git_skip and (not hn or hn.lower() not in git_skip) and al not in seen:
                            seen.add(al)
                            out.append({"alias": a, "detail": det, "source": "config"})
                if v == "__PEEK_EOF__":
                    break
                cur_aliases = [x for x in v.split() if x and not re.search(r"[*?!]", x)]
                hn, usr = "", ""
            elif k == "hostname":
                hn = v
            elif k == "user":
                usr = v

    if not os.environ.get("PEEK_SSH_CONFIG"):
        # Recent shell history
        hpaths = [os.path.expanduser("~/.zsh_history"), os.path.expanduser("~/.bash_history")]
        if os.name == "nt" and os.environ.get("APPDATA"):
            hpaths.append(os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "PowerShell", "PSReadLine", "ConsoleHost_history.txt"))
        for hp in hpaths:
            if not os.path.isfile(hp):
                continue
            try:
                with open(hp, "r", encoding="utf-8", errors="replace") as f:
                    hlines = f.readlines()[-400:]
                for hl in reversed(hlines):
                    hl = re.sub(r"^: \d+:\d+;", "", hl.strip())
                    m = re.match(r"^(?:ssh|peek)\s+(?:-[^\s]+\s+)*([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)(?:[:\s]|$)", hl)
                    if m:
                        uh = m.group(1)
                        hpart = uh.split("@", 1)[1].lower()
                        if hpart not in git_skip and uh.lower() not in seen:
                            seen.add(uh.lower())
                            known_ips.add(hpart)
                            out.append({"alias": uh, "detail": "recent ssh", "source": "history"})
            except OSError:
                pass
        # known_hosts
        kh = os.path.expanduser("~/.ssh/known_hosts")
        if os.path.isfile(kh):
            try:
                with open(kh, "r", encoding="utf-8", errors="replace") as f:
                    for kl in f:
                        kl = kl.lstrip("\ufeff").strip()
                        if not kl or kl[0] in "#|@":
                            continue
                        ff = kl.split()[0]
                        for tok in ff.split(","):
                            h = re.sub(r"^\[([^\]]+)\]:\d+$", r"\1", tok)
                            hl = h.lower()
                            if h and not re.search(r"[*?]", h) and hl not in git_skip and hl not in known_ips and hl not in seen:
                                seen.add(hl)
                                out.append({"alias": h, "detail": "known_hosts", "source": "known_hosts"})
            except OSError:
                pass
    return out


class HubSSHError(ValueError):
    def __init__(self, reason, code="INVALID_SSH"):
        super().__init__(reason)
        self.code = code


def _hub_endpoint(raw, user="", port=""):
    """Keep a custom port in the existing host:path session / pin format."""
    host, sep, embedded_port = raw.partition("#")
    if sep:
        if not embedded_port or (port and port != embedded_port):
            raise HubSSHError("Invalid or conflicting SSH port")
        port = embedded_port
    if port:
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise HubSSHError("SSH port must be between 1 and 65535")
        port = str(int(port))
    if "@" in host:
        login, host = host.split("@", 1)
        if not login or (user and user != login):
            raise HubSSHError("Invalid or conflicting SSH username")
        user = login
    if not re.fullmatch(r"[\w.][\w.-]*", host) or (user and not re.fullmatch(r"[\w.][\w.$+-]*", user)):
        raise HubSSHError("Invalid SSH hostname or username")
    target = f"{user}@{host}" if user else host
    return host, user, port, target + ("#" + port if port else "")


def _hub_check_alias(alias, hostname, user, port):
    import fnmatch
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", alias):
        raise HubSSHError("Invalid SSH alias")
    # OpenSSH uses the first assignment. An earlier wildcard can shadow
    # individual fields in a new Host block even without an exact alias.
    expected = {"hostname": hostname.lower(), "user": user, "port": port or "22"}
    conflict = HubSSHError(f"SSH configuration conflicts with {alias}. Choose another alias or connect without saving.",
                           "ALIAS_CONFLICT")
    for path in _hub_ssh_configs():
        applies = True
        with open(path, encoding="utf-8-sig", errors="replace") as cfg:
            for line in cfg:
                m = re.match(r"^([\w-]+)(?:\s*=\s*|\s+)(.+)", line.partition("#")[0].strip())
                if not m:
                    continue
                key, value = m.group(1).lower(), m.group(2)
                if key == "host":
                    patterns = [x.strip('"').lower() for x in value.split()]
                    if alias.lower() in patterns:
                        raise conflict
                    matches = [pat for pat in patterns if fnmatch.fnmatchcase(alias.lower(), pat.lstrip("!"))]
                    applies = bool(matches) and not any(pat.startswith("!") for pat in matches)
                elif key == "match":
                    applies = value.lower() == "all"
                elif applies and key in expected:
                    actual = value.strip('"')
                    if (actual.lower() if key == "hostname" else actual) != expected[key]:
                        raise conflict


def _hub_append_ssh_config(alias, hostname, user, port=""):
    _hub_check_alias(alias, hostname, user, port)
    cfg = os.environ.get("PEEK_SSH_CONFIG") or os.path.expanduser("~/.ssh/config")
    os.makedirs(os.path.dirname(os.path.abspath(cfg)), mode=0o700, exist_ok=True)
    block = f"\nHost {alias}\n  HostName {hostname}\n  User {user}\n"
    if port:
        block += f"  Port {port}\n"
    with open(cfg, "a", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        f.write(block)


def _hub_resolve_ssh_hostname(host):
    import fnmatch
    hostname, _, _, _ = _hub_endpoint(host)
    if _share_is_ip(hostname) or "." in hostname:
        return hostname
    for path in _hub_ssh_configs():
        applies = False
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as cfg:
                for line in cfg:
                    m = re.match(r"^([\w-]+)(?:\s*=\s*|\s+)(.+)", line.partition("#")[0].strip())
                    if not m:
                        continue
                    key, value = m.group(1).lower(), m.group(2).strip()
                    if key == "host":
                        patterns = [x.strip('"').lower() for x in value.split()]
                        matches = [pat for pat in patterns if fnmatch.fnmatchcase(hostname.lower(), pat.lstrip("!"))]
                        applies = bool(matches) and not any(pat.startswith("!") for pat in matches)
                    elif key == "match":
                        applies = value.lower() == "all"
                    elif applies and key == "hostname":
                        resolved = value.strip('"').replace("%h", hostname)
                        if resolved:
                            return resolved
        except OSError:
            pass
    return hostname


def _hub_shares_cache_path(conf_dir):
    return os.path.join(conf_dir, "shares_cache.json")


def _hub_read_shares_cache(conf_dir):
    fp = _hub_shares_cache_path(conf_dir)
    if not os.path.isfile(fp):
        return {}
    try:
        with open(fp, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _hub_update_shares_cache(conf_dir, host, shares):
    if not host:
        return
    cache = _hub_read_shares_cache(conf_dir)
    clean = []
    for s in shares or ():
        if isinstance(s, dict) and s.get("id") and s.get("url"):
            item = dict(s)
            item["host"] = host
            item["target"] = f"{host}:{item['path']}"
            clean.append(item)
    if clean:
        cache[host] = clean
    else:
        cache.pop(host, None)
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    fp = _hub_shares_cache_path(conf_dir)
    tmp = f"{fp}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", opener=lambda p, fl: os.open(p, fl, 0o600)) as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    os.replace(tmp, fp)


def _hub_decorate_share(s, host):
    out = dict(s)
    out["host"] = host
    out["target"] = f"{host}:{out['path']}" if host else out["path"]
    return out


def _hub_shares_for_state(conf_dir):
    out = []
    if _share_read_registry(conf_dir):
        try:
            for s in _share_ctl("list").get("shares") or ():
                out.append(_hub_decorate_share(s, ""))
        except Exception:
            pass
    cache = _hub_read_shares_cache(conf_dir)
    for host, items in cache.items():
        if not host or not isinstance(items, list):
            continue
        for s in items:
            if isinstance(s, dict) and s.get("id") and s.get("url"):
                out.append(_hub_decorate_share(s, host))
    out.sort(key=lambda x: int(x.get("created") or 0), reverse=True)
    return out


def _hub_ssh_args(host, password):
    hostname, user, port, _ = _hub_endpoint(host)
    args = ["ssh", "-T", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new"]
    config = os.environ.get("PEEK_SSH_CONFIG")
    if config and os.path.isfile(config):
        args += ["-F", config]
    if port:
        args += ["-p", port]
    if password:
        args += ["-o", "NumberOfPasswordPrompts=1", "-o", "PreferredAuthentications=publickey,keyboard-interactive,password"]
    else:
        args += ["-o", "BatchMode=yes"]
    return args, f"{user}@{hostname}" if user else hostname


def _hub_ssh_failure(host, error):
    # Only methods offered by sshd are meaningful. A local file permission
    # failure or a host-key mismatch won't be fixed by retrying a password.
    match = re.search(r"permission denied\s*\(([^)]*)\)", error, re.I)
    methods = {m.strip().lower() for m in match.group(1).split(",")} if match else set()
    result = {"ok": False, "need_password": bool(methods & {"password", "keyboard-interactive"}),
              "target_host": host, "error": error or f"Could not connect to {host}"}
    if "publickey" in methods and not result["need_password"]:
        result.update(code="KEY_ONLY", error="SSH key required. Configure a private key or load it into your SSH agent.")
    return result


def _hub_ensure_local_pubkey():
    import subprocess
    ssh_dir = os.path.expanduser("~/.ssh")
    os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
    for name in ("id_ed25519.pub", "id_rsa.pub", "id_ecdsa.pub"):
        p = os.path.join(ssh_dir, name)
        if os.path.isfile(p):
            try:
                pub = open(p, "r", encoding="utf-8").read().strip()
                if pub.startswith("ssh-") or pub.startswith("ecdsa-"):
                    return pub
            except OSError:
                pass
    key_file = os.path.join(ssh_dir, "id_ed25519")
    try:
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_file, "-q"], check=True, timeout=15, creationflags=NO_CONSOLE)
        return open(key_file + ".pub", "r", encoding="utf-8").read().strip()
    except Exception:
        return ""


@contextmanager
def _hub_ssh_env(password):
    """Give this ssh process its own short-lived helper, never a shared executable."""
    import tempfile

    env = os.environ.copy()
    if not password:
        yield env
        return
    base = os.environ["LOCALAPPDATA"] if os.name == "nt" else _hub_conf_dir()
    base = os.path.abspath(base)
    os.makedirs(base, mode=0o700, exist_ok=True)
    if os.name != "nt":
        st = os.stat(base)
        if st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise HubSSHError(f"SSH authentication requires a private Peek configuration directory: {base}")
    with tempfile.TemporaryDirectory(prefix="peek-askpass-", dir=base) as private:
        if os.name == "nt":
            helper = os.path.join(private, "askpass.cmd")
            body = ('@echo off\r\n"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
                    '-NoProfile -NonInteractive -WindowStyle Hidden -Command '
                    '"[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); '
                    '[Console]::Out.WriteLine($env:PEEK_SSH_PASS)"\r\n')
        else:
            helper = os.path.join(private, "askpass")
            body = '#!/bin/sh\nprintf \'%s\\n\' "$PEEK_SSH_PASS"\n'
        with open(helper + ".tmp", "x", encoding="ascii", newline="") as script:
            script.write(body)
        os.chmod(helper + ".tmp", 0o700)
        os.replace(helper + ".tmp", helper)
        if os.name == "nt" and " " in helper:
            import ctypes
            short = ctypes.create_unicode_buffer(32768)
            if 0 < ctypes.windll.kernel32.GetShortPathNameW(helper, short, len(short)) < len(short):
                helper = short.value
        env.update(PEEK_SSH_PASS=password, SSH_ASKPASS=helper, SSH_ASKPASS_REQUIRE="force",
                   DISPLAY=env.get("DISPLAY") or ":0")
        yield env


class HubPathError(ValueError):
    def __init__(self, code, path):
        self.code = code
        message = {
            "ENOENT": "Folder not found or inaccessible",
            "ENOTDIR": "Not a folder",
            "EACCES": "Permission denied",
            "EMKDIR": "Could not create folder",
            "EINVAL": "Invalid folder name",
        }.get(code, "Cannot open folder")
        super().__init__(f"{message}: {path}")


def _hub_check_path(path, mkdir_name):
    # SSH commands and workspace history use line- and tab-delimited records.
    if re.search(r"[\0\r\n\t]", path + mkdir_name):
        raise HubPathError("EINVAL", mkdir_name or path)
    if mkdir_name and (re.match(r"[/\\]|[A-Za-z]:", mkdir_name) or {".", ".."}.intersection(re.split(r"[/\\]", mkdir_name))):
        raise HubPathError("EINVAL", mkdir_name)


def _hub_local_ls(path_str, mkdir_name=""):
    home = os.path.expanduser("~")
    _hub_check_path(path_str, mkdir_name)
    cur = os.path.abspath(os.path.expanduser(path_str or home))
    if mkdir_name:
        # Check the requested parent before makedirs can recreate a typo.
        os.stat(cur)
        if not os.path.isdir(cur):
            raise HubPathError("ENOTDIR", cur)
        target = os.path.join(cur, mkdir_name)
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            raise HubPathError("EMKDIR", target) from e
        cur = os.path.abspath(target)
    parent = os.path.dirname(cur)
    if not parent or parent == cur:
        parent = ""
    n_img, n_geo, dirs = 0, 0, []
    all_img = WSI_EXT | IMG_EXT
    with os.scandir(cur) as entries:
        for entry in entries:
            nm = entry.name
            try:
                if entry.is_dir():
                    if not nm.startswith("."):
                        dirs.append(nm)
                elif entry.is_file():
                    low = nm.lower()
                    if low.endswith((".geojson", ".geo.json")):
                        n_geo += 1
                    elif os.path.splitext(low)[1] in all_img:
                        n_img += 1
            except OSError:
                # One inaccessible child should not prevent browsing its siblings.
                continue
    dirs.sort(key=lambda s: s.lower())
    jumps = []
    if os.name == "nt":
        for drv in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            dp = f"{drv}:\\"
            if os.path.isdir(dp) and not cur.upper().startswith(dp):
                jumps.append(dp)
    else:
        cand_jumps = [home, "/Volumes", "/data", "/media", "/mnt", "/scratch", "/share"]
        if os.path.isdir("/Volumes"):
            try:
                for v in sorted(os.listdir("/Volumes")):
                    vp = os.path.join("/Volumes", v)
                    if os.path.isdir(vp):
                        cand_jumps.append(vp)
            except OSError:
                pass
        for j in cand_jumps:
            if os.path.isdir(j) and j != cur and j not in jumps:
                jumps.append(j)
    return {"pwd": cur, "parent": parent, "n_img": n_img, "n_geo": n_geo, "dirs": dirs, "jumps": jumps[:8]}


def _hub_remote_ls(proc, cur_dir, mkdir_name=""):
    _hub_check_path(cur_dir, mkdir_name)
    sh_cmd = f"(d={_sh_q(cur_dir or '.')}; mk={_sh_q(mkdir_name or '')}; {HUB_LS_BODY})\n"
    proc.stdin.write(sh_cmd.encode("utf-8"))
    proc.stdin.flush()
    pwd_now, n_img, n_geo, dirs, jumps = "", 0, 0, [], []
    error = None
    while True:
        raw = proc.stdout.readline()
        if not raw:
            return None
        ln = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if ln == "END":
            break
        parts = ln.split("\t", 2)
        tag = parts[0]
        if tag == "ERR" and len(parts) >= 2:
            # Consume the terminating END before the next command can run.
            error = parts[1]
        elif tag == "PWD" and len(parts) >= 2:
            pwd_now = parts[1]
        elif tag == "CNT" and len(parts) >= 3:
            try:
                n_img, n_geo = int(parts[1]), int(parts[2])
            except ValueError:
                pass
        elif tag == "DIR" and len(parts) >= 2 and parts[1] and not parts[1].startswith("."):
            dirs.append(parts[1])
        elif tag == "JMP" and len(parts) >= 2 and parts[1]:
            jumps.append(parts[1])
    if error:
        path = cur_dir.rstrip("/") + "/" + mkdir_name if error == "EMKDIR" else cur_dir
        raise HubPathError(error, path)
    if not pwd_now:
        return None
    parent = ""
    if pwd_now != "/":
        ix = pwd_now.rstrip("/").rfind("/")
        parent = "/" if ix <= 0 else pwd_now[:ix]
    dirs.sort(key=lambda s: s.lower())
    jumps = [j for j in jumps if j != pwd_now]
    return {"pwd": pwd_now, "parent": parent, "n_img": n_img, "n_geo": n_geo, "dirs": dirs, "jumps": jumps}


def _hub_pick_local_py():
    if FROZEN:
        return sys.executable
    import glob
    import subprocess
    if os.environ.get("PEEK_PYTHON"):
        return os.environ["PEEK_PYTHON"]
    home = os.path.expanduser("~")
    pats = [
        f"{home}/miniconda3/envs/*/bin/python", f"{home}/anaconda3/envs/*/bin/python",
        f"{home}/miniforge3/envs/*/bin/python", f"{home}/mambaforge/envs/*/bin/python",
        f"{home}/miniconda3/bin/python3", f"{home}/anaconda3/bin/python3",
        f"{home}/miniforge3/bin/python3", f"{home}/mambaforge/bin/python3",
        "/opt/homebrew/Caskroom/miniforge/base/bin/python3",
        "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
    ]
    venv = (os.path.join(os.environ.get("LOCALAPPDATA", home), "Peek", "venv", "Scripts", "python.exe")
            if os.name == "nt" else os.path.join(home, ".local/share/peek/venv/bin/python"))
    cands = [venv, sys.executable] if os.access(venv, os.X_OK) else [sys.executable]
    for pat in pats:
        for p in sorted(glob.glob(pat)):
            if os.access(p, os.X_OK) and p not in cands:
                cands.append(p)
    sys_py = shutil.which("python3")
    if sys_py and sys_py not in cands:
        cands.append(sys_py)
    code = (
        "import importlib.util as u; f=u.find_spec; "
        "print((f('PIL') is not None) * (1 + 4*(f('tifffile') is not None and f('zarr') is not None and f('numpy') is not None) "
        "+ 2*(f('openslide') is not None)))"
    )
    best, pick = -1, sys.executable
    for c in cands:
        try:
            r = subprocess.run([c, "-c", code], capture_output=True, text=True, timeout=4)
            sc = int(r.stdout.strip().splitlines()[-1])
        except Exception:
            continue
        if sc > best:
            best, pick = sc, c
        if sc >= 7:
            break
    return pick if best > 0 else ""


# ─── Sandboxed HTTPS Share Server & Background Daemon Manager ────────────────────────
def _share_clean_host(raw):
    h = str(raw or "").strip()
    if "@" in h:
        h = h.rsplit("@", 1)[-1]
    if "#" in h:
        h = h.split("#", 1)[0]
    if h.startswith("[") and "]" in h:
        h = h[1:h.index("]")]
    return h.strip()


def _share_is_ip(h):
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def _share_is_loopback(h):
    if h.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _share_detect_hosts(host_hint=""):
    """Order candidate addresses so intranet IPs/FQDNs come first, while SANs cover all."""
    hint = _share_clean_host(host_hint)
    ssh_ip = ""
    ssh_conn = (os.environ.get("SSH_CONNECTION") or "").split()
    if len(ssh_conn) >= 3:
        cand_ip = ssh_conn[2]
        if cand_ip.lower().startswith("::ffff:"):
            cand_ip = cand_ip[7:]
        if _share_is_ip(cand_ip) and not _share_is_loopback(cand_ip):
            ssh_ip = cand_ip

    lan_ips, bridge_ips = [], []

    def _add_ip(ip_s):
        if not _share_is_ip(ip_s) or _share_is_loopback(ip_s):
            return
        ip_obj = ipaddress.ip_address(ip_s)
        if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
            return
        target_list = bridge_ips if ip_s.startswith(("172.17.", "192.168.122.")) else lan_ips
        if ip_s not in lan_ips and ip_s not in bridge_ips:
            target_list.append(ip_s)

    for probe in (("10.255.255.255", 1), ("192.0.2.1", 1)):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(probe)
            _add_ip(s.getsockname()[0])
            break
        except OSError:
            pass
        finally:
            if s:
                try:
                    s.close()
                except OSError:
                    pass

    if sys.platform.startswith("linux") and shutil.which("hostname"):
        try:
            r = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0:
                for tok in r.stdout.split():
                    if ":" not in tok:
                        _add_ip(tok)
        except Exception:
            pass
    # DNS lookups of the machine's own name can take minutes on private
    # networks. Use the interface addresses above and the local node name.
    url_hosts = []

    def _push_url(h):
        if not h or _share_is_loopback(h):
            return
        if not _share_is_ip(h) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", h):
            return
        if h not in url_hosts:
            url_hosts.append(h)

    # Prefer an explicit IP or dotted FQDN hint; if hint is a bare SSH config alias,
    # put the server's actual SSH interface IP ahead of the local alias.
    if hint and (_share_is_ip(hint) or "." in hint):
        _push_url(hint)
    if ssh_ip:
        _push_url(ssh_ip)
    for ip_s in lan_ips:
        _push_url(ip_s)
    if hint:
        _push_url(hint)
    fqdn = platform.node().strip()
    if "." in fqdn and not fqdn.endswith(".invalid"):
        _push_url(fqdn)
    for ip_s in bridge_ips:
        _push_url(ip_s)
    node = fqdn.split(".")[0]
    if node:
        _push_url(node)
    if not url_hosts:
        if hint and _share_is_loopback(hint):
            url_hosts.append(hint)
        else:
            url_hosts.append("127.0.0.1")

    san_hosts = list(url_hosts)
    for extra in (node, fqdn, "localhost", "127.0.0.1", "::1"):
        if extra and extra not in san_hosts:
            if _share_is_ip(extra) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", extra):
                san_hosts.append(extra)
    return url_hosts[0], url_hosts, san_hosts


def _share_find_openssl():
    cands = [
        shutil.which("openssl"),
        os.path.join(os.path.dirname(sys.executable), "openssl"),
        os.path.join(sys.prefix, "bin", "openssl"),
        "/opt/homebrew/bin/openssl",
        "/usr/local/bin/openssl",
        "/usr/bin/openssl",
    ]
    if os.name == "nt":
        cands += [
            os.path.join(sys.prefix, "Library", "bin", "openssl.exe"),
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
        ]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


def _share_make_ssl_context(cert_file, key_file):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
    return ctx


def _share_ensure_tls(conf_dir, san_hosts, cert_path="", key_path=""):
    if cert_path or key_path:
        if not (cert_path and key_path):
            raise RuntimeError("both --tls-cert and --tls-key must be provided together")
        cp = os.path.abspath(os.path.expanduser(cert_path))
        kp = os.path.abspath(os.path.expanduser(key_path))
        _share_make_ssl_context(cp, kp)
        return cp, kp

    tls_dir = os.path.join(conf_dir, "tls")
    os.makedirs(tls_dir, mode=0o700, exist_ok=True)
    cert_file = os.path.join(tls_dir, "cert.pem")
    key_file = os.path.join(tls_dir, "key.pem")
    meta_file = os.path.join(tls_dir, "meta.json")
    now = int(time.time())
    want_set = sorted(set(san_hosts))

    if os.path.isfile(cert_file) and os.path.isfile(key_file) and os.path.isfile(meta_file):
        try:
            with open(meta_file, "r", encoding="utf-8") as mf:
                meta = json.loads(mf.read())
            if int(meta.get("expires") or 0) - now > 30 * 86400 and set(want_set).issubset(set(meta.get("hosts") or [])):
                _share_make_ssl_context(cert_file, key_file)
                return cert_file, key_file
        except Exception:
            pass

    # Keep validity <= 730 days so macOS / iOS browsers accept the leaf certificate (< 825-day limit).
    days = 730
    tag = secrets.token_hex(4)
    tmp_cert = os.path.join(tls_dir, f".cert.{tag}.tmp")
    tmp_key = os.path.join(tls_dir, f".key.{tag}.tmp")
    tmp_cnf = os.path.join(tls_dir, f".openssl.{tag}.cnf")
    generated = False
    last_err = ""

    # The Windows desktop ships the Python certificate backend. A clean Windows
    # installation may have no openssl.exe, or an unrelated one on PATH.
    openssl_bin = "" if FROZEN and os.name == "nt" else _share_find_openssl()
    if openssl_bin:
        dns_entries, ip_entries = [], []
        for h in want_set:
            if _share_is_ip(h):
                ip_entries.append(h)
            elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", h):
                dns_entries.append(h)
        if not dns_entries:
            dns_entries.append("localhost")
        alt_lines = [f"DNS.{i + 1} = {d}" for i, d in enumerate(dns_entries)]
        alt_lines += [f"IP.{i + 1} = {ip}" for i, ip in enumerate(ip_entries)]
        cnf_txt = (
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_cert\n"
            "prompt = no\n"
            "[dn]\n"
            "CN = Peek HTTPS Share\n"
            "O = Peek Whole-Slide Viewer\n"
            "[v3_cert]\n"
            "basicConstraints = critical, CA:FALSE\n"
            "keyUsage = critical, digitalSignature, keyEncipherment\n"
            "extendedKeyUsage = serverAuth\n"
            "subjectAltName = @alt_names\n"
            "[alt_names]\n" + "\n".join(alt_lines) + "\n"
        )
        try:
            with open(tmp_cnf, "w", encoding="utf-8", opener=lambda p, fl: os.open(p, fl, 0o600)) as f:
                f.write(cnf_txt)
            r = subprocess.run(
                [openssl_bin, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-sha256",
                 "-days", str(days), "-keyout", tmp_key, "-out", tmp_cert,
                 "-config", tmp_cnf, "-extensions", "v3_cert"],
                capture_output=True, text=True, timeout=20, creationflags=NO_CONSOLE
            )
            if r.returncode == 0 and os.path.isfile(tmp_cert) and os.path.isfile(tmp_key):
                generated = True
            else:
                last_err = (r.stderr or r.stdout or "").strip()
        except Exception as e:
            last_err = str(e)
        finally:
            try:
                os.remove(tmp_cnf)
            except OSError:
                pass

    if not generated:
        try:
            import datetime as _dt
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

            priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Peek HTTPS Share")])
            sans = []
            for h in want_set:
                if _share_is_ip(h):
                    sans.append(x509.IPAddress(ipaddress.ip_address(h)))
                elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", h):
                    sans.append(x509.DNSName(h))
            now_dt = _dt.datetime.now(_dt.timezone.utc)
            cert_obj = (
                x509.CertificateBuilder()
                .subject_name(subj)
                .issuer_name(subj)
                .public_key(priv.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now_dt - _dt.timedelta(minutes=5))
                .not_valid_after(now_dt + _dt.timedelta(days=days))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True,
                                             data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                             crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.SubjectAlternativeName(sans), critical=False)
                .sign(priv, hashes.SHA256())
            )
            with open(tmp_key, "wb", opener=lambda p, fl: os.open(p, fl, 0o600)) as fk:
                fk.write(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                            serialization.NoEncryption()))
            with open(tmp_cert, "wb", opener=lambda p, fl: os.open(p, fl, 0o600)) as fc:
                fc.write(cert_obj.public_bytes(serialization.Encoding.PEM))
            generated = True
        except Exception as e:
            if not last_err:
                last_err = str(e)

    if not generated:
        for fp in (tmp_cert, tmp_key):
            try:
                os.remove(fp)
            except OSError:
                pass
        raise RuntimeError(f"Could not generate TLS certificate (install openssl): {last_err}")

    try:
        os.chmod(tmp_key, 0o600)
        os.chmod(tmp_cert, 0o600)
    except OSError:
        pass
    _share_make_ssl_context(tmp_cert, tmp_key)
    os.replace(tmp_key, key_file)
    os.replace(tmp_cert, cert_file)
    tmp_meta = os.path.join(tls_dir, f".meta.{tag}.tmp")
    with open(tmp_meta, "w", encoding="utf-8", opener=lambda p, fl: os.open(p, fl, 0o600)) as fm:
        json.dump({"hosts": want_set, "created": now, "expires": now + days * 86400}, fm)
    os.replace(tmp_meta, meta_file)
    return cert_file, key_file


class PeekHTTPServer(ThreadingHTTPServer):
    """Use the bound address directly so even offline startup never waits for reverse DNS."""
    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class ShareTLSServer(PeekHTTPServer):
    """Per-worker TLS handshake (never blocks accept() on stalled clients) + HTTP->HTTPS redirect."""
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True
    is_tls = True

    def __init__(self, server_address, handler_cls, ssl_context, primary_host="127.0.0.1"):
        super().__init__(server_address, handler_cls)
        self.ssl_context = ssl_context
        self.primary_host = primary_host

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(10.0)
            first = request.recv(1, socket.MSG_PEEK)
            if not first:
                self.shutdown_request(request)
                return
            if first[0] != 0x16:
                raw = request.recv(4096).decode("latin1", errors="replace")
                lines = raw.split("\r\n")
                req_path = "/"
                if lines and len(lines[0].split()) >= 2:
                    p = lines[0].split()[1]
                    if p.startswith("/"):
                        req_path = p
                host_hdr = ""
                for hl in lines[1:]:
                    if hl.lower().startswith("host:"):
                        host_hdr = hl.split(":", 1)[1].strip()
                        break
                if not host_hdr:
                    fh = f"[{self.primary_host}]" if ":" in self.primary_host else self.primary_host
                    host_hdr = f"{fh}:{self.server_address[1]}"
                resp = (f"HTTP/1.1 308 Permanent Redirect\r\n"
                        f"Location: https://{host_hdr}{req_path}\r\n"
                        f"Cache-Control: no-store\r\n"
                        f"Connection: close\r\n"
                        f"Content-Length: 0\r\n\r\n").encode("latin1", errors="replace")
                request.sendall(resp)
                self.shutdown_request(request)
                return
            tls_conn = self.ssl_context.wrap_socket(request, server_side=True)
            tls_conn.settimeout(60.0)
        except (ssl.SSLError, OSError, ValueError):
            try:
                request.close()
            except OSError:
                pass
            return
        super().process_request_thread(tls_conn, client_address)


def _share_free_port(bind_addr="0.0.0.0", preferred=0):
    if preferred and int(preferred) > 0:
        p = int(preferred)
        if not 1 <= p <= 65535:
            raise RuntimeError("Port must be between 1 and 65535")
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((bind_addr, p))
        finally:
            s.close()
        return p
    for cand in range(8843, 8900):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((bind_addr, cand))
            return cand
        except OSError:
            pass
        finally:
            s.close()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((bind_addr, 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _share_registry_path(conf_dir):
    return os.path.join(conf_dir, "shares.json")


def _share_read_registry(conf_dir):
    fp = _share_registry_path(conf_dir)
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [e for e in data if isinstance(e, dict) and e.get("id") and e.get("port") and e.get("token")]
    except Exception:
        return []


def _share_write_registry(conf_dir, rows):
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    fp = _share_registry_path(conf_dir)
    tmp = f"{fp}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
    with open(tmp, "w", encoding="utf-8", opener=lambda p, fl: os.open(p, fl, 0o600)) as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    os.replace(tmp, fp)


def _share_probe(entry, stop=False):
    import urllib.request
    ctx = ssl._create_unverified_context()
    endpoint = "/api/share/stop" if stop else "/api/share/health"
    url = f"https://127.0.0.1:{int(entry['port'])}{endpoint}"
    req = urllib.request.Request(
        url,
        data=b"{}" if stop else None,
        headers={"X-Peek-Share": entry["token"], "Content-Type": "application/json"},
        method="POST" if stop else "GET",
    )
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
        with opener.open(req, timeout=1.5) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            if stop:
                return bool(info.get("ok"))
            if info.get("ok") and info.get("id") == entry["id"]:
                return info
    except Exception:
        return None
    return None


def _share_format_public(entry, host_hint=""):
    hint = host_hint or entry.get("host_hint") or ""
    _, url_hosts, _ = _share_detect_hosts(hint)
    qtok = urllib.parse.quote(entry["token"], safe="")
    urls = [f"https://{('[' + h + ']' if ':' in h else h)}:{entry['port']}/s/{qtok}" for h in url_hosts]
    return {
        "id": entry["id"],
        "pid": int(entry.get("pid") or 0),
        "port": int(entry["port"]),
        "url": urls[0],
        "urls": urls,
        "path": entry["path"],
        "ann": entry.get("ann") or "",
        "classes": entry.get("classes") or "",
        "created": int(entry.get("created") or 0),
    }


def _share_spawn_daemon(conf_dir, entry):
    shares_dir = os.path.join(conf_dir, "shares")
    os.makedirs(shares_dir, mode=0o700, exist_ok=True)
    log_path = os.path.join(shares_dir, f"{entry['id']}.log")
    cmd = [sys.executable] if FROZEN else [sys.executable, "-u", os.path.abspath(__file__)]
    cmd += ["--share-daemon", entry["id"]]
    cflags = (0x00000008 | 0x00000200 | NO_CONSOLE) if os.name == "nt" else 0
    with open(log_path, "ab", opener=lambda p, fl: os.open(p, fl, 0o600)) as log_f:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            cwd=os.path.expanduser("~"),
            start_new_session=os.name != "nt",
            close_fds=True,
            creationflags=cflags,
        )
    deadline = time.time() + 12.0
    while time.time() < deadline:
        info = _share_probe(entry)
        if info:
            entry["pid"] = int(info.get("pid") or proc.pid)
            # Intentional detached background daemon: suppress Popen GC ResourceWarning
            proc.returncode = 0
            return True, ""
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    # Do not leave an unregistered share running after a startup timeout.
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    err_tail = ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
            err_tail = lf.read().strip()[-1500:]
    except OSError:
        pass
    return False, err_tail or "HTTPS share daemon failed to start"


def _share_stop_entry(entry):
    info = _share_probe(entry)
    verified_pid = int(info["pid"]) if info and info.get("pid") else 0
    _share_probe(entry, stop=True)
    deadline = time.time() + 2.5
    while time.time() < deadline:
        if not _share_probe(entry):
            break
        time.sleep(0.08)
    else:
        if verified_pid > 0:
            try:
                os.kill(verified_pid, signal.SIGTERM)
            except OSError:
                pass
    if os.name == "nt" and verified_pid > 0:
        # The socket closes before Windows releases the log and working directory.
        import _winapi
        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, verified_pid)
        except OSError:
            return  # Already exited.
        try:
            _winapi.WaitForSingleObject(handle, 2500)
        finally:
            _winapi.CloseHandle(handle)


def _share_ctl(action, params=None):
    import importlib.util
    params = params or {}
    conf_dir = _hub_conf_dir()
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    host_hint = _share_clean_host(params.get("host_hint") or "")

    rows = _share_read_registry(conf_dir)
    live = []
    dirty = False
    for e in rows:
        info = _share_probe(e)
        if info:
            if int(info.get("pid") or 0) != int(e.get("pid") or 0):
                e["pid"] = int(info.get("pid") or 0)
                dirty = True
            live.append(e)
        else:
            dirty = True
    if dirty:
        _share_write_registry(conf_dir, live)

    if action == "list":
        return {"ok": True, "shares": [_share_format_public(e, host_hint) for e in live]}

    if action == "stop":
        want_id = str(params.get("id") or "").strip()
        stop_all = bool(params.get("all"))
        raw_p = str(params.get("path") or "").strip()
        want_p = os.path.realpath(os.path.abspath(os.path.expanduser(raw_p))) if raw_p else ""
        kept, stopped = [], []
        for e in live:
            ep = os.path.realpath(e["path"])
            if stop_all or (want_id and e["id"] == want_id) or (want_p and ep == want_p and not want_id):
                _share_stop_entry(e)
                stopped.append(e["id"])
            else:
                kept.append(e)
        _share_write_registry(conf_dir, kept)
        return {"ok": True, "stopped": stopped, "shares": [_share_format_public(e, host_hint) for e in kept]}

    if action == "rotate":
        want_id = str(params.get("id") or "").strip()
        target = next((e for e in live if e["id"] == want_id), None)
        if not target:
            return {"ok": False, "error": "Share is no longer active"}
        if host_hint:
            target["host_hint"] = host_hint
        _, _, san_hosts = _share_detect_hosts(target.get("host_hint") or "")
        _share_ensure_tls(conf_dir, san_hosts)
        _share_stop_entry(target)
        for _ in range(25):
            try:
                _share_free_port(target.get("bind") or "0.0.0.0", target["port"])
                break
            except OSError:
                time.sleep(0.1)
        else:
            target["port"] = _share_free_port(target.get("bind") or "0.0.0.0", 0)
        target["token"] = secrets.token_urlsafe(24)
        target["created"] = int(time.time())
        _share_write_registry(conf_dir, live)
        ok, err_log = _share_spawn_daemon(conf_dir, target)
        if not ok:
            live = [e for e in live if e["id"] != target["id"]]
            _share_write_registry(conf_dir, live)
            return {"ok": False, "error": "Failed restarting HTTPS share", "log": err_log}
        _share_write_registry(conf_dir, live)
        return {"ok": True, "share": _share_format_public(target, host_hint),
                "shares": [_share_format_public(e, host_hint) for e in live]}

    if action == "start":
        if Image is None and importlib.util.find_spec("PIL") is None:
            return {"ok": False, "missing_packages": "pillow"}
        raw_path = str(params.get("path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "Missing slides folder path"}
        full_path = os.path.abspath(os.path.expanduser(raw_path))
        if not os.path.exists(full_path):
            return {"ok": False, "code": "ENOENT", "error": f"Folder not found: {full_path}"}
        real_path = os.path.realpath(full_path)
        # App normally opens a single file by browsing its parent. Never expand
        # the selected scope to all siblings when creating a link.
        if not os.path.isdir(real_path):
            return {"ok": False, "code": "ENOTDIR", "error": "Choose a slides folder to share."}
        root_dir = real_path

        raw_ann = str(params.get("ann") or "").strip()
        real_ann = ""
        if raw_ann:
            ann_exp = os.path.expanduser(raw_ann)
            ann_abs = ann_exp if os.path.isabs(ann_exp) else os.path.join(root_dir, ann_exp)
            real_ann = os.path.realpath(os.path.abspath(ann_abs))
            if _is_forbidden_dir(real_ann):
                return {"ok": False, "error": f"Cannot use system directory for annotations: {real_ann}"}
            if os.path.exists(real_ann) and not os.path.isdir(real_ann):
                return {"ok": False, "error": f"Annotation path is not a folder: {real_ann}"}
            try:
                os.makedirs(real_ann, exist_ok=True)
            except OSError as e:
                return {"ok": False, "code": "EACCES", "error": f"Cannot create annotation folder {real_ann}: {e}"}
            if not os.access(real_ann, os.W_OK):
                return {"ok": False, "code": "EACCES", "error": f"Annotation folder is not writable: {real_ann}"}

        classes = str(params.get("classes") or "").strip()
        bind_addr = str(params.get("bind") or os.environ.get("PEEK_SHARE_BIND") or "0.0.0.0").strip()
        try:
            req_port = int(params.get("port") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Invalid HTTPS port"}

        for e in live:
            ep = os.path.realpath(e["path"])
            ea = os.path.realpath(e["ann"]) if e.get("ann") else ""
            if ep == real_path and ea == real_ann and (not req_port or int(e["port"]) == req_port):
                if host_hint and e.get("host_hint") != host_hint:
                    e["host_hint"] = host_hint
                    _, _, san_hosts = _share_detect_hosts(host_hint)
                    _share_ensure_tls(conf_dir, san_hosts)
                    _share_write_registry(conf_dir, live)
                return {"ok": True, "reused": True, "share": _share_format_public(e, host_hint),
                        "shares": [_share_format_public(x, host_hint) for x in live]}

        try:
            port = _share_free_port(bind_addr, req_port)
            _, _, san_hosts = _share_detect_hosts(host_hint)
            _share_ensure_tls(conf_dir, san_hosts)
        except Exception as e:
            return {"ok": False, "error": str(e)}

        entry = {
            "id": secrets.token_hex(6),
            "pid": 0,
            "port": port,
            "bind": bind_addr,
            "token": secrets.token_urlsafe(24),
            "path": real_path,
            "ann": real_ann,
            "classes": classes,
            "host_hint": host_hint,
            "created": int(time.time()),
        }
        live.insert(0, entry)
        _share_write_registry(conf_dir, live)
        ok, err_log = _share_spawn_daemon(conf_dir, entry)
        if not ok:
            live = [e for e in live if e["id"] != entry["id"]]
            _share_write_registry(conf_dir, live)
            return {"ok": False, "error": err_log, "log": err_log}
        _share_write_registry(conf_dir, live)
        return {"ok": True, "share": _share_format_public(entry, host_hint),
                "shares": [_share_format_public(x, host_hint) for x in live]}

    return {"ok": False, "error": f"Unknown share action: {action}"}


def _build_shared_app(path_s, ann_s="", classes_s="", overlays=()):
    if Image is None:
        raise RuntimeError("DUSK_VIEW_MISSING pillow")
    path = os.path.abspath(os.path.expanduser(path_s))
    if not os.path.isdir(path):
        raise RuntimeError(f"Choose a slides folder to share: {path}")
    app = App(path, locked=True)
    cli_classes = [c.strip() for c in (classes_s or "").split(",") if c.strip()][:30]
    if cli_classes:
        app.project_classes = [{"name": n, "color": _cls_color(n, i)} for i, n in enumerate(cli_classes)]
    if ann_s:
        od = os.path.expanduser(ann_s)
        target_od = od if os.path.isabs(od) else os.path.join(app.root, od)
        os.makedirs(target_od, exist_ok=True)
        app.set_outline_dir(target_od, cli_classes=cli_classes or None)
    for f in overlays or ():
        f = os.path.expanduser(f)
        if not os.path.isabs(f) and os.path.exists(os.path.join(app.root, f)):
            f = os.path.join(app.root, f)
        f = os.path.abspath(f)
        if os.path.isfile(f):
            app.cli_overlays.append(f)
            app.overlays.from_file(f)
    return app


def run_share_daemon(share_id):
    conf_dir = _hub_conf_dir()
    entry = next((e for e in _share_read_registry(conf_dir) if e.get("id") == share_id), None)
    if not entry:
        print(f"PEEK_SHARE_ERROR share {share_id} not found in registry", file=sys.stderr, flush=True)
        sys.exit(2)
    primary_host, _, san_hosts = _share_detect_hosts(entry.get("host_hint") or "")
    cert_file, key_file = _share_ensure_tls(conf_dir, san_hosts)
    ssl_ctx = _share_make_ssl_context(cert_file, key_file)
    app = _build_shared_app(entry["path"], entry.get("ann") or "", entry.get("classes") or "")
    srv_ref = []
    handler = make_handler(app, share_token=entry["token"], share_id=entry["id"],
                           stop_cb=lambda: srv_ref[0].shutdown() if srv_ref else os._exit(0))
    srv = ShareTLSServer((entry.get("bind") or "0.0.0.0", int(entry["port"])), handler, ssl_ctx, primary_host=primary_host)
    srv_ref.append(srv)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def run_hub(port=0):
    import errno
    import http.cookies
    import subprocess

    conf_dir = _hub_conf_dir()
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    here = os.path.dirname(os.path.abspath(__file__))
    hub_html_path = os.path.join(here, "peek_hub.html")
    if not os.path.isfile(hub_html_path):
        print(f"PEEK_HUB_ERROR peek_hub.html not found in {here}", flush=True)
        sys.exit(2)

    token = secrets.token_urlsafe(24)
    source = os.path.join(here, "peek_server.py") if FROZEN else os.path.abspath(__file__)
    with open(source, "rb") as src:
        server_b64 = base64.b64encode(src.read()).decode("ascii")

    state_lock = threading.RLock()
    # Each native window owns an independent browser and viewer. Legacy Hub
    # clients use the empty window ID. Compare windows can share a viewer
    # process and its SSH tunnel, never a folder browser's command pipe.
    navigation_lock = threading.Lock()
    browsers = {}           # window -> {proc, host, port}
    viewers = {}            # window -> {proc, url, target, ann, classes}
    tickets = {}            # one-use handoffs keep the source alive during window creation
    closed_windows = set()  # ignore requests still in flight when the native window closed
    hub = {
        "clients": {},         # cid -> last_ping_ts
        "busy": 0,             # active long operations counter
        "ever_connected": False,
        "boot_ts": time.time(),
        "bye_ts": 0.0,
    }

    def close_proc(p):
        if not p:
            return
        try:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=2)
        except Exception:
            pass
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass

    def stop_pre_ssh(wid):
        with state_lock:
            ps = browsers.pop(wid, None)
        if ps:
            close_proc(ps["proc"])

    def unused_proc(viewer):
        # Called with state_lock held after removing a reference. Never wait
        # for a child while holding that lock.
        if viewer and not any(v is viewer for v in viewers.values()) and not any(
                t["viewer"] is viewer for t in tickets.values()):
            return viewer["proc"]

    def replace_viewer(wid, viewer=None):
        with state_lock:
            old = viewers.pop(wid, None)
            if viewer:
                viewers[wid] = viewer
            proc = unused_proc(old)
        close_proc(proc)

    def take_browser_ssh(wid, host):
        # Only the folder browser can transfer ownership. Never interrupt a viewer.
        with state_lock:
            ps = browsers.get(wid)
            if ps and ps["host"] == host and ps["proc"].poll() is None:
                return browsers.pop(wid)

    def active_viewer(viewer):
        if viewer and viewer["proc"].poll() is None:
            return {k: viewer[k] for k in ("url", "target", "ann", "classes")}

    def expire_tickets():
        with state_lock:
            now = time.monotonic()
            expired = [key for key, ticket in tickets.items() if ticket["expires"] <= now]
            orphaned = [unused_proc(tickets.pop(key)["viewer"]) for key in expired]
        for proc in orphaned:
            close_proc(proc)

    def fork_viewer(wid, path):
        if not isinstance(path, str) or "\x00" in path or path.startswith(("/", "\\")) or (
                re.match(r"^[A-Za-z]:[/\\]", path) or ".." in path.replace("\\", "/").split("/")):
            return {"ok": False, "error": "Choose a slide within this workspace."}
        with state_lock:
            viewer = viewers.get(wid)
            if not active_viewer(viewer):
                return {"ok": False, "error": "Open a workspace before comparing slides."}
            key = secrets.token_hex(16)
            tickets[key] = {"viewer": viewer, "source": wid, "path": path, "expires": time.monotonic() + 60}
            return {"ok": True, "ticket": key}

    def join_viewer(wid, key):
        expire_tickets()
        with state_lock:
            if wid in viewers:
                return {"ok": False, "error": "This window already has a workspace."}
            ticket = tickets.pop(key, None)
            if not ticket:
                return {"ok": False, "error": "This comparison expired or was already opened."}
            active = active_viewer(ticket["viewer"])
            if not active:
                return {"ok": False, "error": "The original viewer is no longer available."}
            viewers[wid] = ticket["viewer"]
            return {"ok": True, "active": active, "path": ticket["path"], "sourceWindow": ticket["source"]}

    def open_ssh_loop(host, password=""):
        cmd, ssh_target = _hub_ssh_args(host, password)
        vport = _free_tcp_port()
        cmd += ["-o", "ServerAliveInterval=30", "-o", "LogLevel=ERROR",
                "-L", f"{vport}:127.0.0.1:{vport}", ssh_target, HUB_REMOTE_LOOP]
        with _hub_ssh_env(password) as env:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=env, start_new_session=os.name != "nt", creationflags=NO_CONSOLE)
            try:
                dir_info = _hub_remote_ls(proc, ".")
            except HubPathError as e:
                close_proc(proc)
                return {"ok": False, "code": e.code, "error": str(e)}
            except OSError:
                dir_info = None
        if dir_info:
            return {"ok": True, "proc": proc, "port": vport, "dir": dir_info}
        err_txt = ""
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        close_proc(proc)
        try:
            err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return _hub_ssh_failure(host, err_txt)

    def install_key_on_proc(proc):
        pub = _hub_ensure_local_pubkey()
        if not pub:
            return False
        qpub = _sh_q(pub)
        cmd = (
            f'(umask 077; mkdir -p "$HOME/.ssh"; touch "$HOME/.ssh/authorized_keys"; '
            f'grep -qxF {qpub} "$HOME/.ssh/authorized_keys" 2>/dev/null || printf "%s\\n" {qpub} >> "$HOME/.ssh/authorized_keys"; '
            f'printf "PEEK_KEY_OK\\n")\n'
        )
        try:
            proc.stdin.write(cmd.encode("utf-8"))
            proc.stdin.flush()
            while True:
                ln = proc.stdout.readline()
                if not ln or ln.decode("utf-8", errors="replace").strip() == "PEEK_KEY_OK":
                    return bool(ln)
        except Exception:
            return False

    def build_state(wid):
        with state_lock:
            act = active_viewer(viewers.get(wid))
        return {
            "version": VERSION,
            "platform": sys.platform,
            "pinned": _hub_load_pinned(conf_dir),
            "recent": _hub_read_sessions(conf_dir),
            "hosts": _hub_discover_ssh_hosts(),
            "shares": _hub_shares_for_state(conf_dir),
            "active": act,
            "local_home": os.path.expanduser("~"),
        }

    hub_json_path = os.path.join(conf_dir, "desktop.json" if FROZEN else "hub.json")

    def shutdown_all():
        try:
            if os.path.isfile(hub_json_path):
                d = json.loads(open(hub_json_path, "r", encoding="utf-8").read())
                if d.get("pid") == os.getpid():
                    os.remove(hub_json_path)
        except Exception:
            pass
        with state_lock:
            procs = {v["proc"] for v in viewers.values()}
            procs.update(t["viewer"]["proc"] for t in tickets.values())
            procs.update(ps["proc"] for ps in browsers.values())
            browsers.clear()
            viewers.clear()
            tickets.clear()
        for proc in procs:
            close_proc(proc)
        os._exit(0)

    def lifecycle_watchdog():
        while True:
            time.sleep(2.0)
            expire_tickets()
            now = time.time()
            with state_lock:
                if hub["busy"] > 0:
                    continue
                stale = [c for c, ts in hub["clients"].items() if now - ts > 25.0]
                for c in stale:
                    hub["clients"].pop(c, None)
                if FROZEN:  # The native app's lifetime follows the parent pipe.
                    continue
                if hub["clients"]:
                    hub["ever_connected"] = True
                    hub["bye_ts"] = 0.0
                    continue
                if not hub["ever_connected"]:
                    if now - hub["boot_ts"] > 60.0:
                        break
                else:
                    if hub["bye_ts"] == 0.0:
                        hub["bye_ts"] = now
                    elif now - hub["bye_ts"] > 8.0:
                        break
        shutdown_all()

    class HubHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _authed(self, q):
            if self.headers.get("X-Peek-Token") == token or q.get("t") == token:
                return True
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw_cookie)
                    if "peek_tok" in c and c["peek_tok"].value == token:
                        return True
                except Exception:
                    pass
            return False

        def _send_json(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            if u.path == "/api/hub/health":
                self._send_json(200, {"ok": True, "pid": os.getpid()})
                return
            if not self._authed(q):
                self._send_json(403, {"error": "forbidden"})
                return
            if u.path in ("/", "/index.html"):
                html_txt = open(hub_html_path, "r", encoding="utf-8").read().replace("__PEEK_TOKEN__", token)
                body = html_txt.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", f"peek_tok={token}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/api/hub/state":
                self._send_json(200, build_state(self.headers.get("X-Peek-Window", "")))
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlparse(origin).hostname not in ("127.0.0.1", "localhost", "::1"):
                self._send_json(403, {"error": "cross-origin blocked"})
                return
            if not self._authed(q):
                self._send_json(403, {"error": "forbidden"})
                return
            n = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(n) if n > 0 else b"{}"
            try:
                req = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                req = {}

            wid = self.headers.get("X-Peek-Window", "")
            if wid and not re.fullmatch("[a-f0-9]{32}", wid):
                self._send_json(400, {"ok": False, "error": "Invalid window ID."})
                return

            if u.path == "/api/hub/ping":
                cid = str(req.get("cid") or "default")
                with state_lock:
                    hub["clients"][cid] = time.time()
                    hub["ever_connected"] = True
                    hub["bye_ts"] = 0.0
                self._send_json(200, {"ok": True})
                return

            if u.path == "/api/hub/bye":
                # pagehide sends only cid, including during reloads. The native
                # shell alone specifies w after completing save-before-close.
                closing = q.get("w")
                if closing and re.fullmatch("[a-f0-9]{32}", closing):
                    with navigation_lock:
                        closed_windows.add(closing)
                        stop_pre_ssh(closing)
                        replace_viewer(closing)
                cid = str(q.get("cid") or req.get("cid") or "")
                with state_lock:
                    if cid:
                        hub["clients"].pop(cid, None)
                    if not hub["clients"]:
                        hub["bye_ts"] = time.time()
                self._send_json(200, {"ok": True})
                return

            if u.path == "/api/hub/session":
                with navigation_lock:
                    act = req.get("action")
                    if act == "pin" and req.get("target"):
                        _hub_save_pinned(conf_dir, req["target"], req.get("ann") or "", req.get("classes") or "")
                    elif act == "unpin":
                        try:
                            os.remove(os.path.join(conf_dir, "pinned.tsv"))
                        except OSError:
                            pass
                    elif act == "delete":
                        rows = [r for r in _hub_read_sessions(conf_dir)
                                if not (r["target"] == req.get("target") and r["ann"] == (req.get("ann") or ""))]
                        _hub_write_sessions(conf_dir, rows)
                        pin = _hub_load_pinned(conf_dir)
                        if pin and pin["target"] == req.get("target") and pin["ann"] == (req.get("ann") or ""):
                            try:
                                os.remove(os.path.join(conf_dir, "pinned.tsv"))
                            except OSError:
                                pass
                    elif act == "stop":
                        replace_viewer(wid)
                self._send_json(200, build_state(wid))
                return

            with state_lock:
                hub["busy"] += 1
            comparing = u.path in ("/api/hub/fork", "/api/hub/join")
            uses_pipe = comparing or u.path in ("/api/hub/connect", "/api/hub/ls", "/api/hub/open") or (
                u.path == "/api/hub/share" and req.get("action") == "start")
            if uses_pipe:
                navigation_lock.acquire()
            try:
                if uses_pipe and wid in closed_windows:
                    self._send_json(200, {"ok": False, "error": "Window closed."})
                    return
                if comparing:
                    if not wid:
                        self._send_json(400, {"ok": False, "error": "Missing window ID."})
                    elif u.path == "/api/hub/fork":
                        self._send_json(200, fork_viewer(wid, req.get("path", "")))
                    else:
                        self._send_json(200, join_viewer(wid, str(req.get("ticket") or "")))
                    return
                if u.path == "/api/hub/connect":
                    raw_host = str(req.get("host") or "").strip()
                    user = str(req.get("user") or "").strip()
                    ssh_port = str(req.get("port", "")).strip()
                    alias = str(req.get("alias") or "").strip()
                    password = str(req.get("password") or "")
                    save_cfg = bool(req.get("save_config"))
                    inst_key = bool(req.get("install_key"))
                    hostname, user, ssh_port, final_host = _hub_endpoint(raw_host, user, ssh_port)
                    if save_cfg:
                        if not user:
                            raise HubSSHError("Missing SSH username")
                        alias = alias or hostname
                        _hub_check_alias(alias, hostname, user, ssh_port)
                    stop_pre_ssh(wid)
                    res = open_ssh_loop(final_host, password=password)
                    if not res["ok"]:
                        self._send_json(200, res)
                        return
                    try:
                        if save_cfg:
                            _hub_append_ssh_config(alias, hostname, user, ssh_port)
                            # A bare single letter is reserved for Windows drive paths.
                            final_host = alias if len(alias) > 1 else f"{user}@{alias}"
                        key_done = inst_key and install_key_on_proc(res["proc"])
                    except Exception:
                        close_proc(res["proc"])
                        raise
                    with state_lock:
                        browsers[wid] = {"proc": res["proc"], "host": final_host, "port": res["port"]}
                    self._send_json(200, {"ok": True, "host": final_host, "key_installed": key_done, "dir": res["dir"]})
                    return

                if u.path == "/api/hub/ls":
                    host = str(req.get("host") or "").strip()
                    path_s = str(req.get("path") or "").strip()
                    mk = str(req.get("mkdir") or "").strip()
                    if not host:
                        try:
                            d = _hub_local_ls(path_s, mk)
                            self._send_json(200, {"ok": True, "dir": d})
                        except OSError as e:
                            self._send_json(200, {"ok": False, "error": str(e), "code": errno.errorcode.get(e.errno)})
                        return
                    with state_lock:
                        ps = browsers.get(wid)
                    if not ps or ps["host"] != host or ps["proc"].poll() is not None:
                        stop_pre_ssh(wid)
                        res = open_ssh_loop(host)
                        if not res["ok"]:
                            self._send_json(200, res)
                            return
                        ps = {"proc": res["proc"], "host": host, "port": res["port"]}
                        with state_lock:
                            browsers[wid] = ps
                    try:
                        d = _hub_remote_ls(ps["proc"], path_s or ".", mk)
                    except OSError:
                        d = None
                    if not d:
                        stop_pre_ssh(wid)
                        self._send_json(200, {"ok": False, "error": f"Connection to {host} lost"})
                        return
                    self._send_json(200, {"ok": True, "dir": d})
                    return

                if u.path == "/api/hub/open":
                    target = str(req.get("target") or "").strip()
                    ann = str(req.get("ann") or "").strip()
                    classes = str(req.get("classes") or "").strip()
                    pin = bool(req.get("pin"))
                    password = str(req.get("password") or "")
                    inst_key = bool(req.get("install_key"))
                    if not target:
                        self._send_json(400, {"ok": False, "error": "no target specified"})
                        return
                    m = re.match(r"^([^:/\\]{2,}):(.*)$", target) if not os.path.exists(os.path.expanduser(target)) else None
                    host = m.group(1) if m else ""
                    tpath = (m.group(2) or ".") if m else os.path.abspath(os.path.expanduser(target))

                    if not host:
                        if not os.path.exists(tpath):
                            self._send_json(200, {"ok": False, "error": f"No such local folder: {tpath}"})
                            return
                        py_bin = _hub_pick_local_py()
                        if not py_bin:
                            self._send_json(200, {"ok": False, "missing_packages": "pillow", "host": ""})
                            return
                        vport = _free_tcp_port()
                        cmd = [py_bin] if FROZEN else [py_bin, "-u", os.path.abspath(__file__)]
                        cmd += ["--hub-child", "--port", str(vport), "--brand", "Peek", "--path", tpath]
                        if ann:
                            cmd += ["--outlines", os.path.abspath(os.path.expanduser(ann))]
                        if classes:
                            cmd += ["--classes", classes]
                        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, creationflags=NO_CONSOLE)
                    else:
                        if ann.startswith(f"{host}:"):
                            ann = ann[len(host) + 1:]
                        ps = take_browser_ssh(wid, host)
                        if not ps:
                            stop_pre_ssh(wid)
                            res = open_ssh_loop(host, password=password)
                            if not res["ok"]:
                                self._send_json(200, res)
                                return
                            if inst_key:
                                install_key_on_proc(res["proc"])
                            ps = {"proc": res["proc"], "host": host, "port": res["port"]}
                        proc = ps["proc"]
                        vport = ps["port"]
                        ov_args = ""
                        if ann:
                            ov_args += f" --outlines {_sh_q(ann)}"
                        if classes:
                            ov_args += f" --classes {_sh_q(classes)}"
                        py_env = os.environ.get("PEEK_PYTHON") or ""
                        line = (
                            f"PEEK_PY={_sh_q(py_env)}; {HUB_PICK_PY}; "
                            f'exec "$PY" -u -c {_sh_q(HUB_BOOT)} --port {vport} --brand Peek --path {_sh_q(tpath)}{ov_args}'
                        )
                        payload = (line + "\n" + server_b64 + "\n").encode("utf-8")
                        try:
                            proc.stdin.write(payload)
                            proc.stdin.flush()
                        except Exception as e:
                            close_proc(proc)
                            self._send_json(200, {"ok": False, "error": f"Failed sending viewer to {host}: {e}"})
                            return

                    state_line = ""
                    deadline = time.time() + 45.0
                    while time.time() < deadline:
                        raw = proc.stdout.readline()
                        if not raw:
                            break
                        ln = raw.decode("utf-8", errors="replace").strip()
                        if ln.startswith(("DUSK_VIEW_READY", "DUSK_VIEW_MISSING", "DUSK_VIEW_ERROR")):
                            state_line = ln
                            break
                    if state_line.startswith("DUSK_VIEW_READY"):
                        shown = f"{host}:{tpath}" if host else tpath
                        _hub_save_session(conf_dir, shown, ann, classes)
                        if pin:
                            _hub_save_pinned(conf_dir, shown, ann, classes)
                        url = f"http://127.0.0.1:{vport}/"
                        # Keep the current comparison usable if opening its replacement fails.
                        replace_viewer(wid, {"proc": proc, "url": url, "target": shown, "ann": ann, "classes": classes})
                        self._send_json(200, {"ok": True, "url": url, "target": shown, "ann": ann})
                        return
                    if state_line.startswith("DUSK_VIEW_MISSING"):
                        close_proc(proc)
                        pkgs = state_line[len("DUSK_VIEW_MISSING"):].strip()
                        self._send_json(200, {"ok": False, "missing_packages": pkgs, "host": host})
                        return
                    err_msg = state_line[len("DUSK_VIEW_ERROR"):].strip() if state_line.startswith("DUSK_VIEW_ERROR") else "Viewer did not start"
                    err_log = ""
                    close_proc(proc)
                    try:
                        err_log = proc.stderr.read().decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                    self._send_json(200, {"ok": False, "error": err_msg, "log": err_log})
                    return

                if u.path == "/api/hub/setup":
                    host = str(req.get("host") or "").strip()
                    password = str(req.get("password") or "")
                    if host:
                        py_env = os.environ.get("PEEK_PYTHON") or ""
                        rcmd = (f"PEEK_PY={_sh_q(py_env)}; {HUB_PICK_PY}; "
                                f'exec "$PY" -c {_sh_q("exec(" + repr(HUB_INSTALL) + ")")} {HUB_PACKAGES}')
                        scmd, target = _hub_ssh_args(host, password)
                        scmd += ["-o", "ClearAllForwardings=yes", target, HUB_REMOTE_ONE]
                        with _hub_ssh_env(password) as env:
                            r = subprocess.run(scmd, input=rcmd + "\n", capture_output=True, text=True, timeout=300,
                                               env=env, start_new_session=os.name != "nt", creationflags=NO_CONSOLE)
                        if r.returncode == 255:
                            self._send_json(200, _hub_ssh_failure(host, r.stderr.strip()))
                            return
                    else:
                        if FROZEN:
                            self._send_json(200, {"ok": False, "error": "Please reinstall Peek Desktop to restore the bundled image codecs."})
                            return
                        py_bin = _hub_pick_local_py() or sys.executable
                        r = subprocess.run([py_bin, "-c", HUB_INSTALL] + HUB_PACKAGES.split(),
                                           capture_output=True, text=True, timeout=300, creationflags=NO_CONSOLE)
                    log_out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()[-3000:]
                    if r.returncode == 0:
                        self._send_json(200, {"ok": True, "log": log_out})
                    else:
                        self._send_json(200, {"ok": False, "error": f"pip exited with code {r.returncode}", "log": log_out})
                    return

                if u.path == "/api/hub/share":
                    act = str(req.get("action") or "list").strip()
                    if act not in ("list", "start", "stop", "rotate"):
                        self._send_json(400, {"ok": False, "error": f"Invalid share action: {act}"})
                        return
                    target = str(req.get("target") or "").strip()
                    host = str(req.get("host") or "").strip()
                    tpath = str(req.get("path") or "").strip()
                    if target and not tpath:
                        m = re.match(r"^([^:/\\]{2,}):(.*)$", target) if not os.path.exists(os.path.expanduser(target)) else None
                        host = host or (m.group(1) if m else "")
                        tpath = (m.group(2) or ".") if m else os.path.abspath(os.path.expanduser(target))
                    ann = str(req.get("ann") or "").strip()
                    if host and ann.startswith(f"{host}:"):
                        ann = ann[len(host) + 1:]
                    classes = str(req.get("classes") or "").strip()
                    share_id = str(req.get("id") or "").strip()
                    stop_all = bool(req.get("all"))
                    req_port = req.get("port") or 0
                    password = str(req.get("password") or "")
                    inst_key = bool(req.get("install_key"))
                    host_hint = _hub_resolve_ssh_hostname(host) if host else ""
                    ctl_params = {
                        "path": tpath,
                        "ann": ann,
                        "classes": classes,
                        "id": share_id,
                        "all": stop_all,
                        "port": req_port,
                        "host_hint": host_hint,
                    }

                    if not host:
                        if FROZEN:
                            res = _share_ctl(act, ctl_params)
                        else:
                            py_bin = _hub_pick_local_py()
                            if not py_bin and act == "start":
                                self._send_json(200, {"ok": False, "missing_packages": "pillow", "host": ""})
                                return
                            py_bin = py_bin or sys.executable
                            r = subprocess.run(
                                [py_bin, "-u", os.path.abspath(__file__), "--share-ctl", act,
                                 "--share-json", json.dumps(ctl_params, ensure_ascii=False)],
                                capture_output=True, text=True, timeout=30, creationflags=NO_CONSOLE
                            )
                            lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
                            try:
                                res = json.loads(lines[-1]) if lines else {"ok": False, "error": (r.stderr or "Share controller produced no output").strip()}
                            except Exception:
                                res = {"ok": False, "error": (r.stderr or r.stdout or "Failed parsing share response").strip()}
                    else:
                        key_prefix = ""
                        if inst_key:
                            pub = _hub_ensure_local_pubkey()
                            if pub:
                                qpub = _sh_q(pub)
                                key_prefix = (
                                    f'(umask 077; mkdir -p "$HOME/.ssh"; touch "$HOME/.ssh/authorized_keys"; '
                                    f'grep -qxF {qpub} "$HOME/.ssh/authorized_keys" 2>/dev/null || printf "%s\\n" {qpub} >> "$HOME/.ssh/authorized_keys"); '
                                )
                        py_env = os.environ.get("PEEK_PYTHON") or ""
                        rcmd = (
                            f"{key_prefix}PEEK_PY={_sh_q(py_env)}; {HUB_PICK_PY}; "
                            f'exec "$PY" -u -c {_sh_q(HUB_SHARE_BOOT)} {_sh_q(act)}'
                        )
                        scmd, ssh_target = _hub_ssh_args(host, password)
                        scmd += ["-o", "ClearAllForwardings=yes", ssh_target, HUB_REMOTE_ONE]
                        payload = rcmd + "\n" + json.dumps(ctl_params, ensure_ascii=False) + "\n" + server_b64 + "\n"
                        ps = take_browser_ssh(wid, host) if act == "start" else None
                        if ps:
                            # The browser shell already accepts one command per line.
                            # Its final exec replaces the shell with the share controller.
                            proc = ps["proc"]
                            try:
                                out, err = proc.communicate(payload.encode(), timeout=45)
                                r = subprocess.CompletedProcess(proc.args, proc.returncode,
                                    out.decode(errors="replace"), err.decode(errors="replace"))
                            finally:
                                close_proc(proc)
                        else:
                            with _hub_ssh_env(password) as env:
                                r = subprocess.run(
                                    scmd, input=payload, capture_output=True, text=True, timeout=45,
                                    env=env, start_new_session=os.name != "nt", creationflags=NO_CONSOLE
                                )
                        if r.returncode == 255:
                            self._send_json(200, _hub_ssh_failure(host, (r.stderr or "").strip()))
                            return
                        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
                        if lines and lines[-1].startswith("DUSK_VIEW_ERROR"):
                            res = {"ok": False, "error": lines[-1][len("DUSK_VIEW_ERROR"):].strip()}
                        else:
                            try:
                                res = json.loads(lines[-1]) if lines else {"ok": False, "error": (r.stderr or "Remote share controller produced no output").strip()}
                            except Exception:
                                res = {"ok": False, "error": ((r.stderr or "") + "\n" + (r.stdout or "")).strip()[-1000:] or "Remote share failed"}

                    if res.get("missing_packages") and "host" not in res:
                        res["host"] = host
                    if res.get("ok"):
                        if isinstance(res.get("share"), dict):
                            res["share"] = _hub_decorate_share(res["share"], host)
                        if isinstance(res.get("shares"), list):
                            res["shares"] = [_hub_decorate_share(s, host) for s in res["shares"]]
                            if host:
                                _hub_update_shares_cache(conf_dir, host, res["shares"])
                        if act == "start" and tpath:
                            _hub_save_session(conf_dir, f"{host}:{tpath}" if host else tpath, ann, classes)
                    self._send_json(200, res)
                    return

                self._send_json(404, {"error": "unknown endpoint"})
            except (HubPathError, HubSSHError) as e:
                self._send_json(200, {"ok": False, "error": str(e), "code": e.code})
            except (OSError, subprocess.SubprocessError) as e:
                self._send_json(200, {"ok": False, "error": str(e)})
            finally:
                if uses_pipe:
                    navigation_lock.release()
                with state_lock:
                    hub["busy"] = max(0, hub["busy"] - 1)

    srv = PeekHTTPServer(("127.0.0.1", port), HubHandler)
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/?t={urllib.parse.quote(token)}"
    with open(hub_json_path, "w", encoding="utf-8") as f:
        json.dump({"version": VERSION, "port": actual_port, "pid": os.getpid(), "token": token, "url": url}, f)
    try:
        os.chmod(hub_json_path, 0o600)
    except OSError:
        pass
    if FROZEN:
        _watch_parent(shutdown_all)
    threading.Thread(target=lifecycle_watchdog, daemon=True).start()
    print(f"PEEK_HUB_READY {url}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        shutdown_all()


def main():
    ap = argparse.ArgumentParser(description="Peek v2 tile, annotation & desktop hub server")
    ap.add_argument("--version", action="version", version=f"peek_server {VERSION}")
    ap.add_argument("--hub", action="store_true", help="run local desktop App Hub launcher")
    ap.add_argument("--hub-child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--make-icons", metavar="DIR", help="generate peek.png, Peek.icns, and peek.ico into DIR")
    ap.add_argument("--share-https", action="store_true", help="serve a locked read-only slides folder over HTTPS with a secret share link")
    ap.add_argument("--bind", default="0.0.0.0", help="bind address for --share-https (default: 0.0.0.0)")
    ap.add_argument("--host-hint", default="", help="public IP or hostname to embed in the HTTPS share URL & certificate")
    ap.add_argument("--tls-cert", default="", metavar="PEM", help="custom TLS certificate PEM for --share-https")
    ap.add_argument("--tls-key", default="", metavar="PEM", help="custom TLS private key PEM for --share-https")
    ap.add_argument("--share-ctl", choices=("list", "start", "stop", "rotate"), help=argparse.SUPPRESS)
    ap.add_argument("--share-json", default="", help=argparse.SUPPRESS)
    ap.add_argument("--share-daemon", default="", help=argparse.SUPPRESS)
    ap.add_argument("--path", default=".")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--brand", default="Peek", help="name shown in the page header")
    ap.add_argument("-a", "--annotations", "--outlines", dest="outlines", metavar="DIR",
                    help="working annotations live in DIR/<image>.geojson (backups & class config in DIR/.peek/)")
    ap.add_argument("--classes", default="", help="classes offered for annotations, keys 1-9 in this order, e.g. Tumor,Stroma")
    ap.add_argument("--overlay", action="append", default=[], metavar="GEOJSON",
                    help="read-only reference GeoJSON to show on the image")
    a = ap.parse_args()
    if a.make_icons:
        make_app_icons(a.make_icons)
        return
    if a.share_ctl:
        raw_j = a.share_json
        if not raw_j and not sys.stdin.isatty():
            raw_j = sys.stdin.read().strip()
        params = json.loads(raw_j) if raw_j else {}
        print(json.dumps(_share_ctl(a.share_ctl, params), ensure_ascii=False), flush=True)
        return
    if a.share_daemon:
        run_share_daemon(a.share_daemon)
        return
    if a.hub:
        run_hub(0 if "--port" not in sys.argv else a.port)
        return
    if a.share_https:
        global BRAND
        BRAND = a.brand
        try:
            app = _build_shared_app(a.path, a.outlines or "", a.classes or "", a.overlay)
            conf_dir = _hub_conf_dir()
            req_port = a.port if "--port" in sys.argv else 0
            port = _share_free_port(a.bind, req_port)
            primary_host, url_hosts, san_hosts = _share_detect_hosts(a.host_hint)
            cert_file, key_file = _share_ensure_tls(conf_dir, san_hosts, a.tls_cert, a.tls_key)
            ssl_ctx = _share_make_ssl_context(cert_file, key_file)
            tok = secrets.token_urlsafe(24)
            sid = secrets.token_hex(6)
            srv_ref = []
            handler = make_handler(app, share_token=tok, share_id=sid,
                                   stop_cb=lambda: srv_ref[0].shutdown() if srv_ref else os._exit(0))
            srv = ShareTLSServer((a.bind, port), handler, ssl_ctx, primary_host=primary_host)
            srv_ref.append(srv)
        except Exception as e:
            print(f"PEEK_SHARE_ERROR {e}", file=sys.stderr, flush=True)
            sys.exit(2)
        qtok = urllib.parse.quote(tok, safe="")
        urls = [f"https://{('[' + h + ']' if ':' in h else h)}:{port}/s/{qtok}" for h in url_hosts]
        print(f"PEEK_SHARE_READY {urls[0]}", flush=True)
        for extra_u in urls[1:]:
            print(f"PEEK_SHARE_ALT {extra_u}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return
    if a.hub_child:
        # An abrupt hub exit bypasses normal Hub cleanup, including during App startup.
        # Standalone CLI and SSH viewers have their own stdin/timeout semantics.
        _watch_parent(lambda: os._exit(0))
    BRAND = a.brand
    if Image is None:
        print("DUSK_VIEW_MISSING pillow", flush=True)
        sys.exit(3)
    path = os.path.abspath(os.path.expanduser(a.path))
    if not os.path.exists(path):
        print(f"DUSK_VIEW_ERROR no such file or folder: {path}", flush=True)
        sys.exit(2)
    app = App(path)
    cli_classes = [c.strip() for c in a.classes.split(",") if c.strip()][:30]
    if cli_classes:
        app.project_classes = [{"name": n, "color": _cls_color(n, i)} for i, n in enumerate(cli_classes)]
    if a.outlines:
        od = os.path.expanduser(a.outlines)
        target_od = od if os.path.isabs(od) else os.path.join(app.root, od)
        try:
            app.set_outline_dir(target_od, cli_classes=cli_classes or None)
        except (RuntimeError, PermissionError) as e:
            print(f"DUSK_VIEW_ERROR --annotations: {e}", flush=True)
            sys.exit(2)
    for f in a.overlay:
        f = os.path.expanduser(f)
        if not os.path.isabs(f) and os.path.exists(os.path.join(app.root, f)):
            f = os.path.join(app.root, f)
        f = os.path.abspath(f)
        if not os.path.isfile(f):
            print(f"DUSK_VIEW_ERROR no such GeoJSON file: {f}", flush=True)
            sys.exit(2)
        app.cli_overlays.append(f)
        app.overlays.from_file(f)                    # start parsing while the browser opens
    try:
        class Server(PeekHTTPServer):
            request_queue_size = 128          # browsers fire many tile requests at once
            daemon_threads = True
        srv = Server(("127.0.0.1", a.port), make_handler(app))
    except OSError as e:
        print(f"DUSK_VIEW_ERROR port {a.port} is not available: {e}", flush=True)
        sys.exit(4)
    note = "" if (openslide or tifffile) else " (no openslide/tifffile: whole-slide formats need them)"
    if not FROZEN:
        threading.Thread(target=watchdog, daemon=True).start()
    print(f"DUSK_VIEW_READY {a.port}{note}", flush=True)
    if not openslide and not tifffile:
        print("DUSK_VIEW_NO_OPENSLIDE", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
