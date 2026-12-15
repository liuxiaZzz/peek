#!/usr/bin/env python3
"""Dusk View: browse a folder and zoom into huge images (whole-slide pathology images included)
like in QuPath. Tiles are cut here, on the machine that has the files; a browser only shows them.

    python3 dusk_view.py --path /data/slides --port 8765

Started for you by the `peek` command (https://github.com/liuxiaZzz/peek). Needs Pillow; openslide-python + openslide-bin for
whole-slide formats (.svs .ndpi .mrxs .scn ...); numpy for GeoJSON overlays. Listens on 127.0.0.1 only.
"""
import argparse
import base64
import hashlib
import html
import io
import json
import math
import os
import platform
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


# ─── image sources ───────────────────────────────────────────────────────────────
class PilSource:
    """Deep-zoom pyramid for an ordinary image, built lazily level by level."""

    def __init__(self, path):
        img = Image.open(path)
        if img.size[0] * img.size[1] > 500_000_000:          # would need GBs of RAM and minutes
            raise RuntimeError(f"{img.size[0]}×{img.size[1]} is too large for a non-pyramidal image to browse smoothly")
        img.load()
        self.full = img.convert("RGB")
        self.width, self.height = self.full.size
        self.max_level = max(0, math.ceil(math.log2(max(self.width, self.height))))
        self.levels = {self.max_level: self.full}
        self.lock = threading.Lock()
        self.props = {"format": img.format or "image"}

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
        if self.slide.level_count == 1 and max(w, h) > 20000:
            raise RuntimeError(f"{w}×{h} but OpenSlide sees a single level (no pyramid); zooming would be very slow")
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
            raise RuntimeError(f"unsupported axes {axes}")
        self.axes = axes
        store = series.aszarr()
        z = zarr.open(store, mode="r")
        self.levels = [z[str(i)] for i in range(len(series.levels))] if len(series.levels) > 1 else [z]
        shape0 = series.levels[0].shape
        self.height, self.width = shape0[axes.index("Y")], shape0[axes.index("X")]
        self.downs = [self.width / lv.shape[axes.index("X")] for lv in series.levels]
        self.max_level = max(0, math.ceil(math.log2(max(self.width, self.height))))
        self.props = {"format": "OME-TIFF" if self._ome else "TIFF",
                      "levels": len(series.levels)}
        if self._ome:
            om = self._ome
            m = re.search(r'PhysicalSizeX="([^"]+)"', om)
            unit = re.search(r'PhysicalSizeXUnit="([^"]+)"', om)
            if m:
                v = float(m.group(1)); u = unit.group(1) if unit else "µm"
                v = v * {"nm": 1e-3, "mm": 1e3, "m": 1e6}.get(u, 1)
                self.props["mpp_x"] = f"{v:.6g}"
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
    if ext in TIFF_EXT and is_pyramid_tiff(path):
        try:
            return TiffPyramidSource(path)
        except Exception as e:
            errors.append(f"tifffile: {type(e).__name__}: {e}")
    if openslide and ext in WSI_EXT:
        try:
            return SlideSource(path)
        except Exception as e:                       # e.g. a plain (untiled) TIFF
            errors.append(f"openslide: {e}")
    if Image and ext in IMG_EXT:
        try:
            return PilSource(path)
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

    def annotations(self, shift, limit=5000):
        """One row per annotation (not detection) feature, for the annotation list."""
        sx, sy = shift
        feats = np.unique(self.ufeat[~self.udet])[:limit].tolist()
        rows = []
        for fi in feats:
            us = self.feature_units(fi)
            kinds = {int(self.ukind[u]) for u in us}
            area = 0.0
            for u in us:
                if self.ukind[u] != AREA:
                    continue
                for ri in range(int(self.uoff[u]), int(self.uoff[u + 1])):
                    if self.rflag[ri] & NUC:
                        continue
                    q = self.xy[self.roff[ri]:self.roff[ri + 1]].astype(np.float64)
                    a = 0.5 * abs(float(np.dot(q[:, 0], np.roll(q[:, 1], -1)) - np.dot(np.roll(q[:, 0], -1), q[:, 1])))
                    area += -a if self.rflag[ri] & HOLE else a
            b = self.bbox[us.start:us.stop]
            p, ot = self.props[fi]
            name = p.get("name")
            rows.append({"fi": fi, "cls": self.names[int(self.ucls[us.start])],
                         "name": "" if name in (None, "") else str(name),
                         "kind": "area" if kinds == {AREA} else "line" if kinds == {LINE} else "point" if kinds == {POINT} else "mixed",
                         "area": round(area, 1), "parts": len(us),
                         "bbox": [round(float(b[:, 0].min()) - sx, 1), round(float(b[:, 1].min()) - sy, 1),
                                  round(float(b[:, 2].max()) - sx, 1), round(float(b[:, 3].max()) - sy, 1)]})
        return rows

    def geometry(self, fi, shift):
        """A feature's shapes in image coordinates: {"polys": [[outer, hole, …], …]} for areas,
        plus "lines" / "points" for the rest."""
        sx, sy = shift
        polys, lines, points = [], [], []
        for u in self.feature_units(fi):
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

    def describe(self, u, shift):
        fi = int(self.ufeat[u])
        p, ot = self.props[fi]
        lo = int(np.searchsorted(self.ufeat, fi, "left"))
        hi = int(np.searchsorted(self.ufeat, fi, "right"))
        units = range(lo, hi)
        if hi - lo > 200 or self.roff[self.uoff[hi]] - self.roff[self.uoff[lo]] > 50000:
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
        return {"class": self.names[int(self.ucls[u])], "fi": fi, "det": bool(self.udet[u]),
                "type": ot or ("detection" if self.udet[u] else "annotation"),
                "name": "" if name in (None, "") else str(name), "props": _measurements(p),
                "parts": hi - lo, "rings": rings}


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
        x = d.get("x") or {}
        self.xfeat = {str(k): {int(i) for i in v if isinstance(i, int)} for k, v in x.items()
                      if isinstance(v, list)} if isinstance(x, dict) else {}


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
    for d, vis, cols, (sx, sy), fh in layers:
        ox, oy = x0 * ds + sx, y0 * ds + sy
        pad = 4 * ds
        idx = d.query(ox - pad, oy - pad, ox + w * ds + pad, oy + h * ds + pad)
        if not len(idx):
            continue
        det = d.udet[idx]
        keep = vis[d.ucls[idx]] & np.where(det, st.d, st.a)
        if fh is not None:
            keep &= ~fh[d.ufeat[idx]]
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


class App:
    def __init__(self, path):
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.isdir(path):
            self.root, self.start = path, ""
        else:
            self.root, self.start = os.path.dirname(path), os.path.basename(path)
        self.sources = Sources()
        self.thumbs, self.thumb_lock = OrderedDict(), threading.Lock()
        self.host = platform.node().split(".")[0]
        self.overlays = Overlays()
        self.cli_overlays = []                       # --overlay files: shown on the start image(s)
        self.shifts = {}
        self.otiles, self.otile_lock = OrderedDict(), threading.Lock()
        self.outline_dir, self.classes = None, []        # --outlines, --classes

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
        if geo:                                      # images with a GeoJSON next to them get a badge
            for f in files:
                if f["type"] != "geojson":
                    stem = _stem(f["name"])
                    f["ov"] = sum(_ov_match(stem, g) for g in geo)
        if self.outline_dir:                         # … and images outlined already
            for f in files:
                if f["type"] != "geojson":
                    try:
                        if os.path.isfile(self.outline_path(os.path.join(full, f["name"]))):
                            f["ov"], f["ol"] = f.get("ov", 0) + 1, 1
                    except PermissionError:
                        pass
        key = lambda d: d["name"].lower()
        return {"path": _rel(full, self.root) if full != os.path.realpath(self.root) else "",
                "root": self.root, "host": self.host,
                "open": open_name, "entries": sorted(dirs, key=key) + sorted(files, key=key)}

    def thumb(self, rel, size=320):
        key = (rel, size)
        with self.thumb_lock:
            if key in self.thumbs:
                return self.thumbs[key]
        full = self.resolve(rel)
        ext = os.path.splitext(full)[1].lower()
        img = None
        if ext in TIFF_EXT and is_pyramid_tiff(full):
            try:
                img = self.sources.get(full).thumbnail(size)
            except Exception:
                img = None
        if img is None and openslide and ext in WSI_EXT:
            try:
                img = self.sources.get(full).thumbnail(size)     # SlideSource guards huge flat files
            except Exception:
                img = None
        if img is None:
            with Image.open(full) as im:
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

    # ── overlays ──
    def outline_path(self, full):
        """With --outlines: the image's outline file there, <image name without extension>.geojson.
        The name comes from the image, never from the browser."""
        stem = os.path.splitext(os.path.basename(full))[0]
        if stem.lower().endswith(".ome"):
            stem = stem[:-4]
        path = os.path.join(self.outline_dir, stem + ".geojson")
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
            raise PermissionError("the outline file name is taken by a link or a folder")
        return path

    def ov_candidates(self, full):
        """GeoJSON files that belong to an image: its outline file (--outlines), named like it
        next to it, or anything in a folder named like it (CellViT: <slide>/cell_detection/cells.geojson)."""
        d, stem = os.path.dirname(full), _stem(os.path.basename(full))
        out = []
        if self.outline_dir:
            try:
                op = self.outline_path(full)
                if os.path.isfile(op):
                    out.append(op)
            except PermissionError:
                pass
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return out
        out += [os.path.join(d, n) for n in names if _ov_match(stem, n)]
        for n in names:
            sub = os.path.join(d, n)
            if n.lower() == stem and os.path.isdir(sub):
                for top, subdirs, fs in os.walk(sub):
                    if top[len(sub):].count(os.sep) >= 2:
                        subdirs[:] = []
                    out += [os.path.join(top, f) for f in sorted(fs) if f.lower().endswith(GEOJSON_EXT)]
                    if len(out) > 24:
                        break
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
                if path in cli or size <= AUTO_LOAD_MAX or os.path.dirname(path) == self.outline_dir:
                    info = self.overlays.from_file(path).info()
                else:
                    info = {"id": None, "name": os.path.basename(path), "size": size, "state": "available",
                            "file": _rel(path, self.root)}
            except OSError as e:
                info = {"id": None, "name": os.path.basename(path), "state": "error", "error": str(e)}
            info["auto"] = 1
            if self.outline_dir and os.path.dirname(path) == self.outline_dir:
                info["outline"] = 1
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
            fh = None
            if st.xfeat.get(oid):
                fh = np.zeros(len(d.props), bool)
                fh[[i for i in st.xfeat[oid] if 0 <= i < len(d.props)]] = True
            out.append((o, d, vis, cols, self.ov_shift(src, o), fh))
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
        for o, d, vis, cols, shift, fh in reversed(layers):      # the top overlay first
            allow = lambda idx, d=d, vis=vis, fh=fh: (vis[d.ucls[idx]] & np.where(d.udet[idx], st.d, st.a) &
                                                      (True if fh is None else ~fh[d.ufeat[idx]]))
            r = d.hit(x + shift[0], y + shift[1], tol, allow)
            if r and (best is None or (r[1], r[2]) < (best[0][1], best[0][2])):
                best = (r, o, d, cols, shift)
        if not best:
            return {}
        (u, _, _), o, d, cols, shift = best
        out = d.describe(u, shift)
        out.update(overlay=o.name, oid=o.id, color=_hex(cols[d.ucls[u]]))
        return out

    def ov_ready(self, rel, oid):
        o = self.overlays.get(oid)
        if not o or o.state != "ready":
            raise RuntimeError("this overlay is not loaded")
        return o, self.ov_shift(self.sources.get(self.resolve(rel)), o)

    def ov_anns(self, rel, oid):
        o, shift = self.ov_ready(rel, oid)
        d = o.data
        return {"id": oid, "rows": d.annotations(shift),
                "classes": [{"name": n, "color": _hex(c)} for n, c in zip(d.names, d.colors)]}

    def ov_geom(self, rel, oid, fi):
        o, shift = self.ov_ready(rel, oid)
        if not 0 <= fi < len(o.data.props):
            raise RuntimeError("no such object")
        return o.data.geometry(fi, shift)

    def ov_save(self, req):
        """Apply edits from the browser to a GeoJSON file: changed geometries, deleted features,
        split-off pieces and new annotations. The file is rewritten in place (the first time a
        .bak of the original is kept); a file that came from the browser comes back as bytes."""
        rel, oid = req.get("p") or "", req.get("id")
        o = self.overlays.get(oid) if oid else None
        path = None
        if o is None:                                # no overlay yet: a new file (--outlines, or next to the image)
            full = self.resolve(rel)
            if self.outline_dir:
                path = self.outline_path(full)
                os.makedirs(self.outline_dir, exist_ok=True)
            else:
                stem = os.path.splitext(os.path.basename(full))[0]
                path = os.path.join(os.path.dirname(full), stem + ".annotations.geojson")
            if os.path.exists(path):
                raise RuntimeError(os.path.basename(path) + " exists already; load it first")
            shift, doc = (0.0, 0.0), {"type": "FeatureCollection", "features": []}
        else:
            if o.state != "ready":
                raise RuntimeError("this overlay is not loaded")
            shift = self.ov_shift(self.sources.get(self.resolve(rel)), o)
            if o.path:
                path = o.path
                st = os.stat(path)
                if "f" + hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:12] != o.id:
                    raise RuntimeError("the file changed on disk after it was loaded; load it again first")
                with open(path, "rb") as fh:
                    raw = fh.read()
            elif o.raw is not None:
                raw = o.raw
            else:
                raise RuntimeError("this file is too large to edit here")
            doc = orjson.loads(raw) if orjson else json.loads(raw)
            raw = None
        sx, sy = shift

        def geom(g):                                 # image coordinates → the file's
            def mv(c):
                if c and isinstance(c[0], (int, float)):
                    return [round(c[0] + sx, 2), round(c[1] + sy, 2)]
                return [mv(x) for x in c]
            return {"type": g["type"], "coordinates": mv(g["coordinates"])}

        def new_feature(props, g):
            return {"type": "Feature", "id": str(uuid.uuid4()), "geometry": geom(g), "properties": props}

        feats = list(_features(doc))
        edits = {int(k): v for k, v in (req.get("edits") or {}).items()}
        out, extra = [], {}
        for a in req.get("add") or []:
            g = a.get("geometry")
            if not g:
                continue
            src = a.get("from")
            if isinstance(src, int) and 0 <= src < len(feats):          # a piece split off an annotation
                props = json.loads(json.dumps(feats[src].get("properties") or {}))
                extra.setdefault(src, []).append(new_feature(props, g))
            else:
                props = {"objectType": "annotation"}
                if a.get("cls"):
                    c = _rgb(a.get("color")) or (128, 128, 128)
                    props["classification"] = {"name": str(a["cls"]), "color": [int(v) for v in c[:3]]}
                extra.setdefault(-1, []).append(new_feature(props, g))
        for fi, f in enumerate(feats):
            if fi in edits:
                e = edits[fi]
                if e is None:
                    continue                                 # deleted
                if "type" in e:                              # just a geometry
                    e = {"geometry": e}
                f = dict(f)
                if e.get("geometry"):
                    f["geometry"] = geom(e["geometry"])
                if "cls" in e:                               # a new class
                    props = dict(f.get("properties") or {})
                    if e["cls"]:
                        c = _rgb(e.get("color")) or (128, 128, 128)
                        props["classification"] = {"name": str(e["cls"]), "color": [int(v) for v in c[:3]]}
                    else:
                        props.pop("classification", None)
                    f["properties"] = props
            if "type" not in f:
                f = {"type": "Feature", "properties": {}, **f}
            out.append(f)
            out += extra.get(fi, [])
        out += extra.get(-1, [])
        if isinstance(doc, list):
            new = out
        elif isinstance(doc, dict) and isinstance(doc.get("features"), list):
            new = dict(doc)
            new["features"] = out
        else:
            new = {"type": "FeatureCollection", "features": out}
        data = orjson.dumps(new) if orjson else json.dumps(new, ensure_ascii=False, separators=(",", ":")).encode()
        if path is None:                             # from the browser: send it back
            return None, data
        bak = path + ".bak"
        if os.path.exists(path) and not os.path.exists(bak):
            shutil.copy2(path, bak)                  # the original, before peek ever changed it
        tmp = path + ".peek-tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
        if o is not None:
            with self.overlays.lock:
                self.overlays.items.pop(o.id, None)
        info = self.overlays.from_file(path).info()
        if self.outline_dir and os.path.dirname(path) == self.outline_dir:
            info["outline"] = info["auto"] = 1
        return info, None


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


def make_handler(app):
    import time

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, body, ctype, cache=False):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            last_request[0] = time.time()
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            try:
                if u.path == "/":
                    self.send(200, PAGE.replace("__START__", json.dumps(app.start))
                              .replace("__CONF__", json.dumps({"outlines": app.outline_dir or "", "classes": app.classes}))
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
                elif u.path == "/api/ov/anns":
                    self.send(200, json.dumps(app.ov_anns(q["p"], q["id"])), "application/json")
                elif u.path == "/api/ov/geom":
                    self.send(200, json.dumps(app.ov_geom(q["p"], q["id"], int(q["fi"]))), "application/json")
                elif u.path == "/api/ov/hit":
                    r = app.ov_hit(q["p"], q.get("s", ""), float(q["x"]), float(q["y"]), float(q.get("t", 4)))
                    self.send(200, json.dumps(r), "application/json")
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

        def do_POST(self):                           # a GeoJSON dropped into the page, or saved edits
            last_request[0] = time.time()
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if u.path == "/api/ov/save" and 0 < n <= 1 << 30:
                    info, data = app.ov_save(json.loads(self.rfile.read(n)))
                    if data is not None:
                        self.send(200, data, "application/geo+json")
                    else:
                        self.send(200, json.dumps(info), "application/json")
                    return
                if u.path != "/api/ov/upload" or n <= 0 or n > 4 << 30:
                    self.close_connection = True     # the body was not read
                    self.send(400 if u.path == "/api/ov/upload" else 404,
                              json.dumps({"error": "empty or too large (4 GB at most)"}), "application/json")
                    return
                data = self.rfile.read(n)
                name = os.path.basename(q.get("name") or "upload.geojson")
                self.send(200, json.dumps(app.overlays.from_bytes(data, name).info()), "application/json")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send(500, json.dumps({"error": str(e)}), "application/json")
                except Exception:
                    pass
    return Handler


# ─── the page: folder browser + deep-zoom viewer (OpenSeadragon) ────────────────────
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__BRAND__ · __HOST__</title>
<script src="https://cdn.jsdelivr.net/npm/openseadragon@4.1.1/build/openseadragon/openseadragon.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/polygon-clipping@0.15.7/dist/polygon-clipping.umd.min.js"></script>
<style>
:root{--bg:#0f1730;--panel:#16204099;--line:#ffffff1a;--fg:#f4f6ff;--mute:#8f9bc4;--pink:#ff9fd2;--blue:#86abff;--card:#1c2a52}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);
font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","JetBrains Mono",sans-serif}
header{position:fixed;inset:0 0 auto 0;height:52px;display:flex;align-items:center;gap:12px;padding:0 16px;
background:#0f1730cc;backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border-bottom:1px solid var(--line);z-index:10}
.pill{background:var(--pink);color:#2a1030;font-weight:700;border-radius:8px;padding:3px 10px;white-space:nowrap}
.host{background:#4a62ad;color:#fff;border-radius:8px;padding:3px 10px;white-space:nowrap}
.crumbs{display:flex;gap:4px;align-items:center;overflow:hidden;white-space:nowrap;min-width:0;flex:1}
.crumbs a{color:var(--blue);text-decoration:none;cursor:pointer}.crumbs a:hover{color:var(--pink)}.crumbs span{color:var(--mute)}
input{background:#ffffff12;border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:6px 10px;width:200px;outline:none}
input:focus{border-color:var(--pink)}
main{padding:68px 18px 24px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:14px}
.card{display:block;color:inherit;text-decoration:none;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;cursor:pointer;transition:transform .12s,border-color .12s}
.card:hover{transform:translateY(-2px);border-color:var(--pink)}
.thumb{height:150px;display:flex;align-items:center;justify-content:center;background:#0b1226}
.thumb img{max-width:100%;max-height:100%;object-fit:contain}
.thumb .icon{font-size:46px;color:var(--blue)}
.meta{padding:8px 10px}.name{font-size:13px;word-break:break-all;line-height:1.35}.sub{font-size:12px;color:var(--mute)}
.empty{color:var(--mute);padding:40px;text-align:center}
#viewer{position:fixed;inset:52px 0 0 0;display:none;background:#0b1226}
#osd{width:100%;height:100%}
.hud{position:fixed;left:16px;bottom:16px;z-index:11;display:none;gap:8px;flex-wrap:wrap;align-items:center}
.chip{background:#0f1730cc;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid var(--line);
border-radius:10px;padding:6px 10px;font-size:12px;color:var(--fg)}
.chip b{color:var(--pink)}
.btns{position:fixed;right:16px;top:64px;z-index:11;display:none;flex-direction:column;flex-wrap:wrap-reverse;max-height:calc(100vh - 76px);gap:6px}
.btns button{background:#0f1730cc;backdrop-filter:blur(14px);border:1px solid var(--line);color:var(--fg);border-radius:10px;
width:38px;height:38px;font-size:16px;cursor:pointer}.btns button:hover{border-color:var(--pink);color:var(--pink)}
#scalebar{height:6px;background:var(--pink);border-radius:3px;display:inline-block;vertical-align:middle;margin-right:6px}
.err{color:#ff8fb0}
.chip.click{cursor:pointer}.chip.click:hover{border-color:var(--pink)}
#sel,#edit{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
body.drawing #osd{cursor:crosshair}
.tabs{display:flex;gap:4px}.ovp .tabs button{background:none;border:1px solid transparent;font-size:13px;font-weight:600;color:var(--mute);padding:4px 9px}
.ovp .tabs button.on{background:#ffffff12;border-color:var(--line);color:var(--pink)}
.pane{display:flex;flex-direction:column;gap:10px}
.antools{display:flex;gap:5px;flex-wrap:wrap;align-items:center}
.ovp .antools button.on{background:var(--pink);color:#2a1030;border-color:var(--pink)}
.ovp .antools button:disabled{opacity:.4;cursor:default;border-color:var(--line);color:var(--fg)}
.ovp .antools input,.ovp .antools select{flex:1;min-width:0;width:auto;background:#ffffff12;border:1px solid var(--line);border-radius:8px;padding:5px 9px;color:var(--fg);font:inherit;font-size:12px}
.ovp button.pri{background:var(--pink);color:#2a1030;border-color:var(--pink);font-weight:700}
.anr{display:flex;align-items:center;gap:7px;padding:3px 6px;border-radius:7px;cursor:pointer;min-width:0}
.anr:hover{background:#ffffff0d}.anr.on{background:#ffe14d1f;outline:1px solid #ffe14d66}
.anr .cn{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.anr .cc{color:var(--mute);font-variant-numeric:tabular-nums;white-space:nowrap;font-size:12px}
.anr.del .cn{text-decoration:line-through;color:var(--mute)}.anr .mk{color:var(--pink);font-size:11px}
.ang{color:var(--mute);font-size:11px;margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#anmsg{color:var(--pink)}
.dbar{position:fixed;left:16px;top:64px;z-index:11;display:none;flex-direction:column;align-items:flex-start;gap:6px;max-width:calc(100vw - 86px)}
body.viewing.annot .dbar{display:flex}body.viewing.ovopen .dbar{max-width:calc(100vw - 406px)}
body.viewing.adjopen .dbar{max-width:calc(100vw - 376px)}
.drow{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.dbar button{background:#0f1730cc;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid var(--line);color:var(--fg);
border-radius:10px;height:34px;min-width:34px;padding:0 9px;font:inherit;font-size:13px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.dbar button:hover:not(:disabled){border-color:var(--pink)}.dbar button.on{border-color:var(--pink);background:#43285ae6;color:var(--pink)}
.dbar button:disabled{opacity:.4;cursor:default}
.dbar kbd{font:inherit;font-size:11px;color:var(--mute)}
.dbar .sw{margin:0;border:1px solid #ffffff66}
.dbar input{height:34px;width:150px;display:none}.dbar.adding input{display:block}.dbar.adding #dadd{display:none}
.dbar #dsave.dirty{background:var(--pink);color:#2a1030;border-color:var(--pink);font-weight:700}
.dsep{width:1px;height:22px;background:var(--line)}
.dbar .dhint{color:var(--mute);display:block;max-width:640px}.dbar .dhint b{color:var(--pink);font-weight:600}
.btns button#drawbtn.on{border-color:var(--pink);color:var(--pink)}
.ovp .antools .clsb{display:flex;align-items:center;gap:5px;padding:3px 8px}
.ovp .antools .clsb.on{background:#ffffff1f;border-color:var(--pink);color:var(--fg)}
.clsb kbd{font:inherit;font-size:10px;color:var(--mute);border:1px solid var(--line);border-radius:4px;padding:0 4px}
.btns button.on{border-color:var(--pink);color:var(--pink)}
.adjp{position:fixed;right:64px;top:64px;z-index:13;width:286px;display:none;flex-direction:column;gap:8px;padding:12px 14px;font-size:13px;
background:#0f1730eb;backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border:1px solid var(--line);border-radius:12px}
body.viewing.adjopen .adjp{display:flex}body.viewing.ovopen .adjp{right:384px}
.adjp label{display:grid;grid-template-columns:62px 1fr 46px;align-items:center;gap:8px}
.adjp input[type=range]{width:100%;accent-color:var(--pink);padding:0;border:none;background:none}
.adjp .v{color:var(--mute);font-variant-numeric:tabular-nums;text-align:right;font-size:12px}
.adjp .row{display:flex;gap:6px;flex-wrap:wrap;align-items:center}.adjp .row .sp{flex:1}
.adjp .sep{height:1px;background:var(--line);margin:2px 0}
.adjp button{background:#ffffff12;border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:4px 9px;cursor:pointer;font:inherit;font-size:12px;white-space:nowrap}
.adjp button:hover:not(:disabled){border-color:var(--pink);color:var(--pink)}
.adjp button.on{border-color:var(--pink);background:#43285ae6;color:var(--pink)}
.adjp button:disabled{opacity:.4;cursor:default}
.ovp{position:fixed;top:52px;right:0;bottom:0;width:320px;z-index:12;display:none;flex-direction:column;gap:10px;padding:14px;
overflow:auto;background:#0f1730eb;backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border-left:1px solid var(--line);font-size:13px}
body.viewing.ovopen .ovp{display:flex}body.viewing.ovopen #viewer{right:320px}body.viewing.ovopen .btns{right:336px}
.ovh{display:flex;align-items:center;gap:8px}.ovh b{color:var(--pink);font-size:14px}.sp{flex:1}
.ovp button{background:#ffffff12;border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:5px 9px;cursor:pointer;font:inherit;font-size:12px}
.ovp button:hover{border-color:var(--pink);color:var(--pink)}
.ovp input{width:auto;padding:0;border:none;background:none;accent-color:var(--pink)}
.ovp input[type=range]{width:100%}
.ovp input[type=color]{width:18px;height:18px;cursor:pointer;flex:none}
.ovp input[type=color]::-webkit-color-swatch-wrapper{padding:0}.ovp input[type=color]::-webkit-color-swatch{border:none;border-radius:4px}
.ovadd{display:flex;gap:6px;flex-wrap:wrap}
.ovf{position:relative;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:7px 30px 7px 10px}
.ovn{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ovf .x{position:absolute;right:4px;top:5px;padding:0 7px;border:none;background:none;font-size:16px;color:var(--mute)}
.ovf .lnk{padding:1px 8px;margin-left:6px}
.ovt{color:var(--mute);font-size:11px;text-transform:uppercase;letter-spacing:.06em;margin-top:2px}
.ovo{display:grid;grid-template-columns:1fr 1fr;gap:5px 10px}
.ovo label,.ovc{display:flex;align-items:center;gap:7px;cursor:pointer;min-width:0}
.ovc{padding:2px 0}.ovc .cn{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ovc .cc,.ovg .cc{color:var(--mute);font-variant-numeric:tabular-nums;white-space:nowrap}
.ovc.in{padding-left:22px}
.ovg{display:flex;align-items:center;gap:7px;padding:4px 0 2px;margin-top:2px;border-top:1px solid #ffffff0d;font-weight:600}
.ovg .cn{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ovp .ovg .tw{border:none;background:none;padding:0;width:14px;color:var(--mute);font-size:12px}
.ovcl{max-height:46vh;overflow:auto;margin-top:2px;padding-right:4px;user-select:none;-webkit-user-select:none}
.ovtools{display:flex;gap:5px;flex-wrap:wrap;align-items:center;margin-top:4px}
.ovp .ovtools button{padding:3px 8px}
.ovp .ovtools input[type=search]{flex:1 1 100%;background:#ffffff12;border:1px solid var(--line);border-radius:8px;padding:5px 9px;color:var(--fg);outline:none}
.ovp .ovtools input[type=search]:focus{border-color:var(--pink)}
.sw{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}
#ovsel table{width:100%;border-collapse:collapse;font-size:12px;margin-top:4px}
#ovsel td{padding:2px 0;border-bottom:1px solid #ffffff0d;vertical-align:top}
#ovsel td:last-child{text-align:right;padding-left:10px;font-variant-numeric:tabular-nums;word-break:break-all}
#drop{position:fixed;inset:52px 0 0 0;z-index:20;display:none;align-items:center;justify-content:center;pointer-events:none;
background:#0f1730b3;border:3px dashed var(--pink);color:var(--pink);font-size:20px;font-weight:700}
.modal{position:fixed;inset:0;z-index:30;display:none;align-items:center;justify-content:center;background:#0009}
.mbox{width:min(560px,92vw);max-height:75vh;display:flex;flex-direction:column;background:#16204a;border:1px solid var(--line);border-radius:14px;overflow:hidden}
.mh{display:flex;gap:10px;align-items:center;padding:12px 14px;border-bottom:1px solid var(--line)}
.mh b{color:var(--pink)}.mh .path{color:var(--mute);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.mh button{background:none;border:none;color:var(--mute);font-size:18px;cursor:pointer}
.pk{overflow:auto;padding:6px}
.pk a{display:flex;gap:8px;padding:7px 10px;border-radius:8px;color:var(--fg);text-decoration:none;cursor:pointer}
.pk a:hover{background:#ffffff12;color:var(--pink)}.pk .sub{margin-left:auto}
</style></head><body>
<header><span class="pill">__BRAND__</span><span class="host">__HOST__</span><div class="crumbs" id="crumbs"></div>
<input id="filter" data-ph="filter" autocomplete="off"></header>
<main id="browser"><div class="grid" id="grid"></div></main>
<div id="viewer"><div id="osd"></div><svg id="edit"></svg><svg id="sel"></svg></div>
<div class="hud" id="hud"><span class="chip" id="title"></span><span class="chip" id="dims"></span>
<span class="chip" id="zoom"></span><span class="chip click" id="xfchip" data-tip="xftip" onclick="xfChip(event)" style="display:none"></span><span class="chip" id="scale"><span id="scalebar"></span><span id="scaletext"></span></span>
<span class="chip click" id="ovchip" data-tip="ovtip" onclick="setPanel(!ovPanel)" style="display:none"></span></div>
<div class="btns" id="btns"><button data-tip="back" onclick="back()">←</button>
<button data-tip="prev" onclick="step(-1)">‹</button><button data-tip="next" onclick="step(1)">›</button>
<button data-tip="fit" onclick="fitHome()">⤢</button>
<button data-tip="full" onclick="toggleFull()">⛶</button>
<button data-tip="rottip" id="rotbtn" onclick="xfRotate(event.shiftKey?-90:90)">↻</button>
<button data-tip="fliptip" id="flipbtn" onclick="xfFlip(event.shiftKey?'v':'h')">⇄</button>
<button data-tip="adjtip" id="adjbtn" onclick="adjPanel()">◐</button>
<button data-tip="drawtip" id="drawbtn" onclick="edBar()">✎</button>
<button data-tip="ovtip" onclick="setPanel(!ovPanel)">◇</button></div>
<div class="dbar" id="dbar"><div class="drow">
<button data-tool="" data-tip="tselect">↖ <span data-t="bselect"></span></button>
<button data-tool="poly" data-tip="tpoly">⬠ <span data-t="bpoly"></span></button>
<button data-tool="free" data-tip="tfree">〰 <span data-t="bfree"></span></button>
<span class="dsep"></span>
<button data-tool="add" data-tip="tadd">⊕ <span data-t="badd"></span></button>
<button data-tool="sub" data-tip="tsub">⊖ <span data-t="bsub"></span></button>
<button data-tool="split" data-tip="tsplit">✂ <span data-t="bsplit"></span></button>
<button data-act="del" data-tip="tdel">🗑</button>
<span class="dsep"></span><span class="drow" id="dcls"></span>
<button id="dadd" data-tip="addcls">＋</button><input id="dnew" data-ph="newcls" maxlength="60" autocomplete="off">
<span class="dsep"></span>
<button data-act="undo" data-tip="tundo">↶</button><button data-act="redo" data-tip="tredo">↷</button>
<button data-act="save" id="dsave" data-tip="tsave"></button>
<button data-act="close" data-tip="drawoff">×</button></div>
<div class="chip dhint" id="dhint"></div></div>
<div class="adjp" id="adjp"><div class="row"><b style="color:var(--pink)">◐ <span data-t="adjust"></span></b><span class="sp"></span>
<button onclick="adjPanel(false)">×</button></div>
<label><span data-t="bright"></span><input type="range" id="adj-b" min="-100" max="100" step="1"><span class="v" id="adjv-b"></span></label>
<label><span data-t="contrast"></span><input type="range" id="adj-c" min="-100" max="100" step="1"><span class="v" id="adjv-c"></span></label>
<label><span>Gamma</span><input type="range" id="adj-g" min="-100" max="100" step="1"><span class="v" id="adjv-g"></span></label>
<label><span data-t="satur"></span><input type="range" id="adj-s" min="0" max="300" step="5"><span class="v" id="adjv-s"></span></label>
<div class="row"><button onclick="adjAuto()" data-t="auto"></button><button id="invbtn" onclick="adjInvert()" data-tip="invtip">◑ <span data-t="invert"></span></button><span class="sp"></span><button onclick="adjSet(ADJ0)" data-t="reset"></button></div>
<div class="sep"></div>
<div class="row"><b style="color:var(--pink)">↻ <span data-t="orient"></span></b><span class="sp"></span><button id="xfreset" onclick="xfReset()" data-t="reset"></button></div>
<div class="row"><button onclick="xfRotate(-90)" data-tip="rotl">↺ 90°</button><button onclick="xfRotate(90)" data-tip="rotr">↻ 90°</button><button id="xf-fh" onclick="xfFlip('h')" data-tip="fliph">⇄ <span data-t="fliphshort"></span></button><button id="xf-fv" onclick="xfFlip('v')" data-tip="flipv">⇅ <span data-t="flipvshort"></span></button></div>
<label><span data-t="angle"></span><input type="range" id="xf-r" min="-180" max="180" step="1"><span class="v" id="xfv-r"></span></label>
<div class="sub" data-t="adjhint"></div></div>
<aside class="ovp" id="ovp">
<div class="ovh"><div class="tabs"><button data-tab="ov">◇ <span data-t="overlays"></span></button>
<button data-tab="an">✎ <span data-t="annotations"></span><span id="andirty"></span></button></div>
<span class="sp"></span><button onclick="setPanel(false)">×</button></div>
<div class="pane" id="pane-ov">
<div class="ovadd"><button onclick="ovPick()" data-t="fromserver"></button><button onclick="$('ovfile').click()" data-t="fromlocal"></button>
<input type="file" id="ovfile" accept=".geojson,.json,application/geo+json,application/json" multiple hidden></div>
<div class="sub" data-t="drophint"></div>
<div id="ovfiles"></div>
<div class="ovo" id="ovopts">
<label><input type="checkbox" id="ovA"><span data-t="ann"></span></label><label><input type="checkbox" id="ovD"><span data-t="det"></span></label>
<label><input type="checkbox" id="ovFA"><span data-t="fillann"></span></label><label><input type="checkbox" id="ovFD"><span data-t="filldet"></span></label>
<label><input type="checkbox" id="ovShow"><span data-t="show"></span></label>
<label style="grid-column:1/-1"><span data-t="opacity"></span><input type="range" id="ovOp" min="0.05" max="1" step="0.05"></label>
<label style="grid-column:1/-1"><span data-t="fillop" style="white-space:nowrap"></span><input type="range" id="ovFO" min="0" max="0.8" step="0.05"></label></div>
<div id="ovcls"><div class="ovt"><span data-t="classes"></span><span id="ovclsn"></span></div>
<div class="ovtools" id="ovctools"><input type="search" id="ovcf" data-ph="clsfilter" autocomplete="off">
<button data-act="all" data-t="all"></button><button data-act="none" data-t="nonecls"></button>
<button data-act="inv" data-t="inv"></button><button data-act="sort"></button></div>
<div id="ovclasses" class="ovcl"></div><div class="sub" id="ovchint" data-t="clshint"></div></div>
</div>
<div class="pane" id="pane-an">
<div class="antools"><button data-act="bar" data-t="openbar"></button></div>
<div class="antools" id="antarget-row"><span class="sub" data-t="saveto"></span><select id="antarget"></select></div>
<div class="sub" id="anmsg"></div>
<div class="antools"><button class="pri" data-act="save" data-t="ansave"></button><button data-act="undo" data-t="anundo"></button>
<button data-act="discard" data-t="andiscard"></button></div>
<div class="ovt"><span data-t="annlist"></span><span id="ancount"></span></div>
<div class="antools"><button data-act="vall" data-t="all"></button><button data-act="vnone" data-t="nonecls"></button></div>
<div id="anlist" class="ovcl"></div>
</div>
<div id="ovsel"></div>
<div class="sub" data-t="keys" style="margin-top:auto"></div>
</aside>
<div id="drop" data-t="dropzone"></div>
<div class="modal" id="ovpick" onclick="if(event.target===this)pickClose()"><div class="mbox">
<div class="mh"><b data-t="picktitle"></b><span class="path" id="pkpath"></span><button onclick="pickClose()">×</button></div>
<div class="pk" id="pklist"></div></div></div>
<script>
const START = __START__, CONF = __CONF__;      // CONF: --outlines folder, --classes
// UI language follows the browser: Chinese for zh-*, English otherwise
const ZH = (navigator.language || "").toLowerCase().startsWith("zh");
const T = ZH ? {root:"根目录", empty:"这里没有图片或子文件夹", folder:"文件夹", slide:"切片 · ", loading:"载入中…", levels:" 层",
  zoom:"缩放", newtab:"⌘+点击：在新标签页打开", filter:"筛选文件名…", back:"返回文件夹 (Esc)", prev:"上一张 (←)", next:"下一张 (→)",
  fit:"适应窗口 (0)", full:"全屏 (f)",
  ovtip:"叠加层 GeoJSON (o)", overlays:"叠加层", fromserver:"+ 服务器上的文件", fromlocal:"+ 本机文件",
  drophint:"也可以直接把 .geojson 拖到图上。和图片同名的 .geojson 会自动载入。", dropzone:"松开，把 GeoJSON 叠到图上",
  none:"还没有叠加层", ann:"注释", det:"检测 / 细胞", fillann:"填充注释", filldet:"填充检测", show:"显示叠加层 (h)",
  opacity:"不透明度", classes:"分类", unclassified:"未分类", objects:" 个对象", notloaded:"未载入", load:"载入", remove:"移除",
  queued:"排队中…", uploading:"上传中", reading:"读取文件…", parsing:"解析 JSON…", indexing:"建立索引", selected:"选中的对象",
  picktitle:"选择服务器上的 GeoJSON", pickempty:"这里没有 .geojson / .json 文件", up:"上一级", uploadfail:"上传失败",
  keys:"r/⇧R 旋转 · x/y 翻转 · i 反色 · a 注释 · d 检测 · ⇧F 填充检测 · h 显示/隐藏 · e 勾画 · ⌘Z 撤销 · Esc 取消选中",
  types:{annotation:"注释", detection:"检测", cell:"细胞", tile:"图块", tma:"TMA 芯"},
  clsfilter:"筛选分类…", all:"全选", nonecls:"全不选", inv:"反选", byname:"名称", bycount:"数量",
  clshint:"Shift+点击：连选一段 · ⌥+点击：只看这一个（再点一次恢复）· 全选/全不选只作用于筛出来的分类",
  drawtip:"勾画工具条 (e)", drawoff:"关闭工具条 (e)", openbar:"✎ 打开勾画工具条 (e)",
  bselect:"选择", bpoly:"多边形", bfree:"手绘", badd:"加上", bsub:"挖掉", bsplit:"分割",
  tselect:"选择：点一个注释 (m)", tpoly:"画新注释：逐点点击，双击结束；拖动仍是平移 (p)", tfree:"画新注释：按住拖动，松开就完成 (l)",
  tadd:"加上：画一块并进选中的注释", tsub:"挖掉：从选中的注释里去掉画出的区域", tsplit:"分割：画一条完整穿过选中注释的线",
  tdel:"删除选中的注释 (Delete)", addcls:"加一个分类", newcls:"新分类名，回车", tundo:"撤销 (⌘Z)", tredo:"重做 (⇧⌘Z)", tsave:"保存 (⌘S)",
  dsel:"点一个注释选中它。选中后：<b>加上 / 挖掉 / 分割</b> 改形状，数字键改分类，Delete 删除。",
  dpoly:"<b>多边形</b>：逐点点击，点起点、双击或 Enter 结束 · 拖动是平移 · Backspace 删上一个点 · Esc 回到选择",
  dfree:"<b>手绘</b>：按住拖动画出轮廓，松开就完成 · 空格+拖动平移 · 滚轮缩放 · Esc 回到选择",
  dop:"在选中的注释上画：按住拖动，或逐点点击后双击结束 · Esc 回到选择",
  dsplit:"画一条完整穿过选中注释的线：按住拖动，或逐点点击后双击结束 · Esc 回到选择",
  dnosel:"先选中一个注释（↖ 选择）", savelbl:"保存",
  annotations:"注释", annew:"＋ 新注释", anclsph:"新注释的分类（可不填）", saveto:"保存到", newfile:"新文件",
  anadd:"⊕ 加上", ansub:"⊖ 挖掉", ansplit:"✂ 分割", andel:"🗑 删除", ansave:"保存", anundo:"↶ 撤销", andiscard:"放弃修改",
  annlist:"注释列表", annone:"这张图上还没有注释", deleted:"已删除", unsaved:"有还没保存的注释修改，确定离开吗？",
  hintsel:"点选一个注释（在图上或列表里）来修改它，或者画一个新注释。",
  hintedit:"⊕ 加上 / ⊖ 挖掉：在图上画出区域；✂ 分割：画一条穿过它的线；🗑 删除整个注释。",
  hintdraw:"按住拖动自由画，或逐点点击；双击或 Enter 完成 · Backspace 删上一个点 · Esc 取消",
  hintsplit:"画一条完整穿过注释的线（拖动或逐点点击），双击或 Enter 完成 · Esc 取消",
  splitmiss:"这条线没有把注释分成两块，要完整穿过它。", emptyres:"挖完什么都不剩了，注释被删除（可以撤销）。",
  saving:"保存中…", savedto:"已保存：", savefail:"保存失败：", needlib:"编辑工具没有载入（需要能访问 cdn.jsdelivr.net）",
  downloaded:"这个文件来自你的电脑，修改后的版本已下载：", outlinefile:"勾画文件", clskeys:"点分类或按 1–9：新注释用这个分类，选中的注释改成这个分类",
  fillop:"填充浓度", adjtip:"图像显示 / 旋转翻转 (b)", adjust:"图像显示", bright:"亮度", contrast:"对比度", satur:"饱和度",
  auto:"自动", reset:"重置", invert:"反色", invtip:"反色显示 (i)", orient:"旋转与翻转", angle:"角度",
  rottip:"顺时针旋转 90° (r) · Shift+点击：逆时针 90° (⇧R)", fliptip:"左右翻转 (x) · Shift+点击：上下翻转 (y)",
  rotl:"逆时针旋转 90° (⇧R)", rotr:"顺时针旋转 90° (r)", fliph:"左右翻转 (x)", flipv:"上下翻转 (y)",
  fliphshort:"左右", flipvshort:"上下", xftip:"图像方向 · 点击打开面板，⌥+点击复位 (⇧0)",
  adjhint:"只改显示，不改文件；叠加层与保存的勾画坐标不受影响。双击滑块单独复位。"}
 : {root:"Home", empty:"No images or folders here", folder:"Folder", slide:"Slide · ", loading:"Loading…", levels:" levels",
  zoom:"Zoom", newtab:"⌘-click: open in a new tab", filter:"Filter by name…", back:"Back to folder (Esc)", prev:"Previous (←)",
  next:"Next (→)", fit:"Fit to window (0)", full:"Full screen (f)",
  ovtip:"GeoJSON overlays (o)", overlays:"Overlays", fromserver:"+ File on the server", fromlocal:"+ From this computer",
  drophint:"Or drop a .geojson onto the image. A .geojson named like the image loads by itself.", dropzone:"Drop to overlay the GeoJSON",
  none:"No overlays yet", ann:"Annotations", det:"Detections / cells", fillann:"Fill annotations", filldet:"Fill detections",
  show:"Show overlays (h)", opacity:"Opacity", classes:"Classes", unclassified:"Unclassified", objects:" objects",
  notloaded:"not loaded", load:"Load", remove:"Remove", queued:"waiting…", uploading:"uploading", reading:"reading…",
  parsing:"parsing JSON…", indexing:"indexing", selected:"Selected object", picktitle:"Choose a GeoJSON on the server",
  pickempty:"No .geojson or .json files here", up:"Up", uploadfail:"Upload failed",
  keys:"r/⇧R rotate · x/y flip · i invert · a annotations · d detections · ⇧F fill · h show/hide · e toolbar · ⌘Z undo · Esc deselect",
  types:{annotation:"annotation", detection:"detection", cell:"cell", tile:"tile", tma:"TMA core"},
  clsfilter:"Filter classes…", all:"All", nonecls:"None", inv:"Invert", byname:"name", bycount:"count",
  clshint:"Shift-click: a range · ⌥-click: only this one (again: all back) · All / None act on the filtered classes",
  drawtip:"Annotation toolbar (e)", drawoff:"Close the toolbar (e)", openbar:"✎ Open the annotation toolbar (e)",
  bselect:"Select", bpoly:"Polygon", bfree:"Freehand", badd:"Add", bsub:"Cut out", bsplit:"Split",
  tselect:"Select: click an annotation (m)", tpoly:"New annotation: click point by point, double-click to finish; dragging still pans (p)",
  tfree:"New annotation: drag to draw, release to finish (l)",
  tadd:"Add: draw an area to merge into the selected annotation", tsub:"Cut out: remove the drawn area from the selected annotation",
  tsplit:"Split: draw a line right across the selected annotation", tdel:"Delete the selected annotation (Delete)",
  addcls:"Add a class", newcls:"New class name, Enter", tundo:"Undo (⌘Z)", tredo:"Redo (⇧⌘Z)", tsave:"Save (⌘S)",
  dsel:"Click an annotation to select it. Then <b>Add / Cut out / Split</b> change its shape, number keys its class, Delete removes it.",
  dpoly:"<b>Polygon</b>: click point by point, click the start, double-click or Enter to finish · dragging pans · Backspace removes a point · Esc back to Select",
  dfree:"<b>Freehand</b>: drag to draw the outline, release to finish · Space+drag pans · scroll to zoom · Esc back to Select",
  dop:"Draw on the selected annotation: drag, or click points and double-click to finish · Esc back to Select",
  dsplit:"Draw a line right across the selected annotation: drag, or click points and double-click · Esc back to Select",
  dnosel:"Select an annotation first (↖ Select)", savelbl:"Save",
  annotations:"Annotations", annew:"+ New annotation", anclsph:"Class for new ones (optional)", saveto:"Save to", newfile:"new file",
  anadd:"⊕ Add", ansub:"⊖ Cut out", ansplit:"✂ Split", andel:"🗑 Delete", ansave:"Save", anundo:"↶ Undo", andiscard:"Discard",
  annlist:"Annotations", annone:"No annotations on this image yet", deleted:"deleted", unsaved:"There are unsaved annotation changes. Leave anyway?",
  hintsel:"Select an annotation (on the image or in the list) to change it, or draw a new one.",
  hintedit:"⊕ Add / ⊖ Cut out: draw the area on the image · ✂ Split: draw a line across it · 🗑 Delete the whole annotation.",
  hintdraw:"Drag to draw freehand, or click point by point; double-click or Enter to finish · Backspace removes a point · Esc cancels",
  hintsplit:"Draw a line right across the annotation (drag or click points); double-click or Enter to finish · Esc cancels",
  splitmiss:"The line did not cut the annotation in two; it has to go right across.", emptyres:"Nothing was left, so the annotation was deleted (Undo brings it back).",
  saving:"Saving…", savedto:"Saved: ", savefail:"Could not save: ", needlib:"The editing tools did not load (they need cdn.jsdelivr.net)",
  downloaded:"This file came from your computer; the edited version was downloaded: ", outlinefile:"outline file",
  clskeys:"Click a class or press 1–9: new annotations get it, and the selected one is changed to it",
  fillop:"Fill strength", adjtip:"Display / rotate & flip (b)", adjust:"Display", bright:"Brightness", contrast:"Contrast",
  satur:"Saturation", auto:"Auto", reset:"Reset", invert:"Invert", invtip:"Invert image colors (i)", orient:"Rotate & flip", angle:"Angle",
  rottip:"Rotate 90° clockwise (r) · Shift-click: 90° counter-clockwise (⇧R)", fliptip:"Flip horizontally (x) · Shift-click: flip vertically (y)",
  rotl:"Rotate 90° counter-clockwise (⇧R)", rotr:"Rotate 90° clockwise (r)", fliph:"Flip horizontally (x)", flipv:"Flip vertically (y)",
  fliphshort:"Flip H", flipvshort:"Flip V", xftip:"Orientation · click for panel, ⌥-click to reset (⇧0)",
  adjhint:"Changes only the display, not the file; overlays and saved coordinates stay true. Double-click a slider to reset it."};
document.documentElement.lang = ZH ? "zh" : "en";
document.querySelectorAll("[data-tip]").forEach(b => b.title = T[b.dataset.tip]);
document.querySelectorAll("[data-ph]").forEach(i => i.placeholder = T[i.dataset.ph]);
document.querySelectorAll("[data-t]").forEach(e => e.textContent = T[e.dataset.t]);
let dir = "", entries = [], images = [], osd = null, current = null, mpp = null, curInfo = null;
const $ = id => document.getElementById(id);
const enc = encodeURIComponent;
const fmt = n => n > 1e9 ? (n/1e9).toFixed(1)+" GB" : n > 1e6 ? (n/1e6).toFixed(1)+" MB" : (n/1e3).toFixed(0)+" KB";
const join = (a, b) => a ? a + "/" + b : b;

function crumbs(path, file) {
  const parts = path ? path.split("/") : [];
  let html = `<a href="#">${T.root}</a>`, acc = "";
  for (const p of parts) { acc = join(acc, p); html += `<span>/</span><a href="#${enc(acc)}">${esc(p)}</a>`; }
  if (file) html += `<span>/</span><span style="color:var(--fg)">${esc(file)}</span>`;
  $("crumbs").innerHTML = html;
}
function esc(s){return s.replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}

// The URL hash is the place (folder or image): links, ⌘-click into new tabs, back/forward and
// refresh all go through route().
let listed = null;
async function route() {
  if (edDirty() && location.hash !== ED.hash) {          // unsaved annotation changes: save (--outlines) or ask
    if (CONF.outlines) await edSave();
    if (edDirty() && !confirm(T.unsaved)) { history.replaceState(null, "", ED.hash || location.pathname); return; }
    edReset();
  }
  const h = decodeURIComponent(location.hash.slice(1));
  const r = await fetch("/api/list?p=" + enc(h || START || "")); const d = await r.json();
  if (d.error) { showBrowser(); $("grid").innerHTML = `<div class="empty err">${esc(d.error)}</div>`; return; }
  if (listed !== d.path) { dir = d.path; entries = d.entries; images = entries.filter(e => e.type !== "dir"); listed = d.path; $("filter").value = ""; }
  if (d.open) { showImage(d.open); return; }
  showBrowser(); crumbs(dir); render();
}
function openDir(path) { location.hash = "#" + enc(path); }
function openImage(name) { location.hash = "#" + enc(join(dir, name)); }
window.addEventListener("hashchange", route);
function render() {
  const f = $("filter").value.toLowerCase();
  const list = entries.filter(e => !f || e.name.toLowerCase().includes(f));
  if (!list.length) { $("grid").innerHTML = `<div class="empty">${T.empty}</div>`; return; }
  $("grid").innerHTML = list.map(e => {
    const p = join(dir, e.name);
    if (e.type === "dir") return `<a class="card" href="#${enc(p)}"><div class="thumb"><span class="icon">📁</span></div>
      <div class="meta"><div class="name">${esc(e.name)}</div><div class="sub">${T.folder}</div></div></a>`;
    return `<a class="card" href="#${enc(p)}" title="${T.newtab}"><div class="thumb"><img loading="lazy" src="/api/thumb?p=${enc(p)}" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'icon',textContent:'🖼'}))"></div>
      <div class="meta"><div class="name">${esc(e.name)}</div><div class="sub">${e.type === "slide" ? T.slide : ""}${fmt(e.size)}${e.ov ? " · ◇ GeoJSON" : ""}</div></div></a>`;
  }).join("");
}
$("filter").addEventListener("input", render);

function showBrowser() {
  $("browser").style.display = ""; $("viewer").style.display = "none"; document.body.classList.remove("viewing");
  $("hud").style.display = "none"; $("btns").style.display = "none"; $("filter").style.display = ""; current = null;
  OV.image = null; OV.list = []; OV.selected = null; pickClose(); edReset();
}
async function showImage(name) {
  const p = join(dir, name); current = name;
  $("browser").style.display = "none"; $("viewer").style.display = "block"; $("filter").style.display = "none";
  document.body.classList.add("viewing");
  $("hud").style.display = "flex"; $("btns").style.display = "flex"; crumbs(dir, name);
  $("title").innerHTML = `<b>${esc(name)}</b>`; $("dims").textContent = T.loading; $("zoom").textContent = ""; $("scale").style.display = "none";
  if (OV.image !== p) edReset();
  ED.hash = location.hash;
  OV.image = p; OV.list = []; OV.selected = null; OV.imgReady = false; OV.token++; curInfo = null; xfLoad(p); drawSel(); ovUpdate();
  const r = await fetch("/api/info?p=" + enc(p)); const info = await r.json();
  if (current !== name) return;
  if (info.error) { $("dims").innerHTML = `<span class="err">${esc(info.error)}</span>`; if (osd) osd.close(); return; }
  curInfo = info;
  const pr = info.props || {};
  mpp = pr.mpp_x ? parseFloat(pr.mpp_x) : null;
  $("dims").textContent = `${info.width.toLocaleString()} × ${info.height.toLocaleString()} px` +
    (pr.objective ? ` · ${pr.objective}×` : "") + (mpp ? ` · ${mpp.toFixed(3)} µm/px` : "") + (pr.vendor ? ` · ${pr.vendor}` : "") +
    (pr.format && pr.format !== "PNG" && pr.format !== "JPEG" ? ` · ${pr.format}${pr.levels ? " " + pr.levels + T.levels : ""}` : "");
  const source = { width: info.width, height: info.height, tileSize: info.tileSize, tileOverlap: info.overlap,
    minLevel: 0, maxLevel: info.maxLevel, getTileUrl: (l, x, y) => `/api/tile?p=${enc(p)}&l=${l}&x=${x}&y=${y}` };
  if (!osd) {
    osd = OpenSeadragon({ element: $("osd"), showNavigationControl: false, showNavigator: true, navigatorPosition: "BOTTOM_RIGHT",
      navigatorBackground: "#0f1730", navigatorBorderColor: "#ff9fd2", navigatorDisplayRegionColor: "#ff9fd2",
      maxZoomPixelRatio: 4, visibilityRatio: 0.2, constrainDuringPan: false, animationTime: 0.6, springStiffness: 9,
      zoomPerScroll: 1.35, imageLoaderLimit: 8, timeout: 60000, preserveViewport: false, gestureSettingsMouse: { clickToZoom: false },
      smoothTileEdgesMinZoom: Infinity,      // OSD 4.1's edge-smoothing sketch path drops viewport flip above 110% zoom
      subPixelRoundingForTransparency: OpenSeadragon.SUBPIXEL_ROUNDING_OCCURRENCES.ALWAYS });   // no hairline seams between tiles
    osd.addHandler("animation", hud); osd.addHandler("open", hud);
    osd.addHandler("open", () => { xfApply(false); fitHome(true); OV.imgReady = true; OV.layer = null; OV.key = ""; ovLayerRefresh(); drawSel(); drawEdit(); });
    osd.addHandler("update-viewport", drawSel);
    osd.addHandler("rotate", () => { drawSel(); drawEdit(); });
    osd.addHandler("flip", () => { drawSel(); drawEdit(); });
    osd.addHandler("canvas-key", e => { e.preventDefaultAction = true; });
    osd.addHandler("canvas-click", e => { if (e.quick && !ED.tool) ovClick(e.position); });
    edInstall();
    osd.addHandler("tile-drawing", adjDraw);
    if (osd.navigator) osd.navigator.addHandler("tile-drawing", adjDraw);
  }
  osd.open(source);
  ovInit(p);
}
function hud() {
  if (!osd || !osd.world.getItemAt(0)) return;
  const item = osd.world.getItemAt(0);
  const z = item.viewportToImageZoom(osd.viewport.getZoom(true));       // screen px per image px
  $("zoom").textContent = `${T.zoom} ${(z * 100).toFixed(z < 0.1 ? 1 : 0)}%`;
  if (mpp) {
    const umPerScreenPx = mpp / z, target = 120 * umPerScreenPx;
    const nice = [1,2,5,10,20,50,100,200,500,1000,2000,5000,10000].find(v => v >= target * 0.5) || target;
    $("scalebar").style.width = (nice / umPerScreenPx) + "px";
    $("scaletext").textContent = nice >= 1000 ? (nice / 1000) + " mm" : nice + " µm"; $("scale").style.display = "";
  }
}
function back() { openDir(dir); }
function step(d) {
  if (!current || !images.length) return;
  let i = images.findIndex(e => e.name === current); i = (i + d + images.length) % images.length;
  openImage(images[i].name);
}
function toggleFull() { document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen(); }
document.addEventListener("keydown", e => {
  if (edKeyDown(e)) return;
  if (["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName)) {
    if (e.key === "Escape") {
      if (e.target.id === "filter") { e.target.value = ""; render(); }
      if (e.target.id === "ovcf") { e.target.value = ""; CLS.filter = ""; ovPanelRender(); }
      e.target.blur();
    }
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if ($("ovpick").style.display === "flex") { if (e.key === "Escape") pickClose(); return; }
  if (current) {
    if (e.code === "Space" && !e.repeat) { ED.space = true; if (ED.tool) e.preventDefault(); return; }
    if (e.key === "Escape") { if (OV.selected) { OV.selected = null; drawSel(); ovPanelRender(); } else back(); }
    else if (e.key === "ArrowRight") step(1); else if (e.key === "ArrowLeft") step(-1);
    else if (e.code === "Digit0" && e.shiftKey) xfReset();
    else if (e.key === "0") fitHome(); else if (e.key === "f") toggleFull();
    else if (e.key === "r") xfRotate(90); else if (e.key === "R") xfRotate(-90);
    else if (e.key === "[") xfRotate(-5); else if (e.key === "]") xfRotate(5);
    else if (e.key === "{") xfRotate(-1); else if (e.key === "}") xfRotate(1);
    else if (e.key === "x" || e.key === "X") xfFlip("h"); else if (e.key === "y" || e.key === "Y") xfFlip("v");
    else if (e.key === "i" || e.key === "I") adjInvert();
    else if (e.key === "o") setPanel(!ovPanel); else if (e.key === "b") adjPanel();
    else if (e.key === "h") ovToggle("show"); else if (e.key === "a") ovToggle("a");
    else if (e.key === "d") ovToggle("d"); else if (e.key === "F") ovToggle("fd");
  } else if (e.key === "/") { e.preventDefault(); $("filter").focus(); }
});
document.addEventListener("keyup", e => { if (e.code === "Space") ED.space = false; });
window.addEventListener("blur", () => { ED.space = false; });

// ─── GeoJSON overlays ─────────────────────────────────────────────────────────────
// The server draws them into transparent tiles (a second OpenSeadragon layer); the style
// (which files, classes, colors, fills) is part of the tile URL, so changing it swaps the layer.
const OV = { image: null, list: [], layer: null, key: "", token: 0, imgReady: false, selected: null, timer: null };
const store = (s, k, v) => { try { if (v === undefined) return JSON.parse(s.getItem(k)); s.setItem(k, JSON.stringify(v)); } catch (e) { return null; } };
// Settings live in localStorage, which is per port, and every peek gets a new port; the small
// ones also go into a cookie, which all ports of localhost share, so they stay from run to run.
const PREFS = (() => { try { const m = document.cookie.match(/(?:^|; )peek_prefs=([^;]*)/); return m ? JSON.parse(decodeURIComponent(m[1])) || {} : {}; } catch (e) { return {}; } })();
const PREF_OV = ["a", "d", "fa", "fd", "fo", "show", "op", "sort", "tab"];
function prefsSave() {
  PREFS.ov = {}; for (const k of PREF_OV) if (ovSt[k] !== undefined) PREFS.ov[k] = ovSt[k];
  PREFS.panel = ovPanel ? 1 : 0;
  try { document.cookie = "peek_prefs=" + encodeURIComponent(JSON.stringify(PREFS)) + "; path=/; max-age=31536000; SameSite=Strict"; } catch (e) {}
}
let ovSt = Object.assign({ a: 1, d: 1, fa: 0, fd: 1, fo: 0.37, show: 1, op: 0.9, h: [], c: {} }, store(localStorage, "peek.ovstyle") || {}, PREFS.ov || {});
let ovPanel = PREFS.panel !== undefined ? PREFS.panel === 1 : store(localStorage, "peek.ovpanel") === 1;
document.body.classList.toggle("ovopen", ovPanel);
const ovSave = () => { store(localStorage, "peek.ovstyle", ovSt); prefsSave(); };
function setPanel(open) { ovPanel = open; store(localStorage, "peek.ovpanel", open ? 1 : 0); prefsSave(); document.body.classList.toggle("ovopen", open); requestAnimationFrame(() => { drawSel(); drawEdit(); }); }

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
  for (const k of ["b", "c", "g", "s"]) $("adj-" + k).value = v[k];
  $("adjv-b").textContent = (v.b > 0 ? "+" : "") + v.b; $("adjv-c").textContent = "×" + c.toFixed(2);
  $("adjv-g").textContent = g.toFixed(2); $("adjv-s").textContent = v.s + "%";
  $("invbtn").classList.toggle("on", !!inv);
  xfUi();
}
function adjInvert() { adjSet(Object.assign({}, ADJ.v, { inv: ADJ.v.inv ? 0 : 1 })); }
function xfUi() {
  const r = Math.round(normDeg(XF.rot)), active = r !== 0 || XF.fh || XF.fv;
  $("xf-r").value = r;
  $("xfv-r").textContent = (r > 0 ? "+" : "") + r + "°";
  $("xf-fh").classList.toggle("on", XF.fh);
  $("xf-fv").classList.toggle("on", XF.fv);
  $("xfreset").disabled = !active;
  $("rotbtn").classList.toggle("on", r !== 0);
  $("flipbtn").classList.toggle("on", XF.fh || XF.fv);
  $("flipbtn").textContent = XF.fv && !XF.fh ? "⇅" : "⇄";
  const parts = [];
  if (r) parts.push("↻ " + (r > 0 ? "+" : "") + r + "°");
  if (XF.fh) parts.push("⇄");
  if (XF.fv) parts.push("⇅");
  const chip = $("xfchip");
  chip.style.display = parts.length ? "" : "none";
  chip.innerHTML = `<b>${parts.join(" · ")}</b>`;
  $("adjbtn").classList.toggle("on", ADJ.key !== "id" || active);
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
  try { auto = await (await fetch("/api/ov/auto?p=" + enc(p))).json(); } catch (e) {}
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
function ovUpdate() { ovPanelRender(); ovPoll(); ovLayerRefresh(); anRefresh(); }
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
function ovStyleKey() {
  const ids = OV.list.filter(o => o.state === "ready").map(o => o.id);
  if (!ids.length || !ovSt.show) return "";
  const x = edExclude();
  return b64url(JSON.stringify({ o: ids, h: ovSt.h, c: ovSt.c, a: ovSt.a, d: ovSt.d, fa: ovSt.fa, fd: ovSt.fd, fo: ovSt.fo,
                                 x: Object.keys(x).length ? x : undefined }));
}
function ovLayerRefresh() {
  if (!osd || !curInfo || !OV.imgReady) return;
  const key = ovStyleKey();
  if (key === OV.key) { if (OV.layer) OV.layer.setOpacity(ovSt.op); return; }
  OV.key = key; const token = ++OV.token; OV.layer = null;
  // remove every overlay layer except `keep` (several can pile up when the style changes quickly)
  const drop = keep => { if (token !== OV.token) return; const main = osd.world.getItemAt(0);
    for (let i = osd.world.getItemCount() - 1; i >= 1; i--) { const it = osd.world.getItemAt(i); if (it !== keep && it !== main) osd.world.removeItem(it); } };
  const s = OV.selected;                       // the selected object was hidden: let it go
  if (s && (ovSt.h.includes(s.class) || !(["annotation", "tma"].includes(s.type) ? ovSt.a : ovSt.d))) { OV.selected = null; drawSel(); ovPanelRender(); }
  if (!key) { drop(null); OV.selected = null; drawSel(); return; }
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
  $(id).addEventListener("change", e => { ovSt[k] = e.target.checked ? 1 : 0; ovSave(); ovLayerRefresh(); e.target.blur(); });
$("ovOp").addEventListener("input", e => { ovSt.op = +e.target.value; ovSave(); if (OV.layer) OV.layer.setOpacity(ovSt.op); });
$("ovFO").addEventListener("input", e => {          // new tiles: wait until the slider rests a moment
  ovSt.fo = +e.target.value; ovSave(); clearTimeout(OV.foTimer); OV.foTimer = setTimeout(ovLayerRefresh, 180); });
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
  const act = e.target.dataset.act; if (!act) return;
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
  $("ovcf").style.display = many ? "" : "none"; $("ovchint").style.display = cls.size > 1 ? "" : "none";
  $("ovclsn").textContent = cls.size > 1 ? ` · ${cls.size - ovSt.h.filter(n => cls.has(n)).length}/${cls.size}` : "";
  $("ovctools").querySelector('[data-act="sort"]').textContent = "↕ " + (ovSt.sort === "name" ? T.byname : T.bycount);
  const rows = [...cls].filter(([n]) => clsMatch(n))
    .sort(ovSt.sort === "name" ? (a, b) => (a[0] === "") - (b[0] === "") || natural(a[0], b[0]) : (a, b) => b[1].count - a[1].count);
  const groups = new Map();
  for (const r of rows) { const g = clsGroup(r[0]); if (g) (groups.get(g) || groups.set(g, []).get(g)).push(r); }
  for (const [g, rs] of groups) if (rs.length < 3) groups.delete(g);            // not worth a group
  const row = ([n, c], inner) => `<label class="ovc${inner ? " in" : ""}"><input type="checkbox" data-cls="${esc(n)}" ${ovSt.h.includes(n) ? "" : "checked"}>
     <input type="color" data-col="${esc(n)}" value="${ovSt.c[n] || c.color}"><span class="cn" title="${esc(n)}">${n ? esc(inner ? n.slice(inner.length).replace(/^[:\s_-]+/, "") || n : n) : T.unclassified}</span>
     <span class="cc">${c.count.toLocaleString()}</span></label>`;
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
      <span class="cn" title="${esc(g)}">${esc(g)}</span><span class="cc">${on}/${rs.length} · ${sum.toLocaleString()}</span></div>`;
    if (!folded) for (const x of rs) { h += row(x, g); CLS.shown.push(x[0]); }
  }
  $("ovclasses").innerHTML = h || `<div class="sub">–</div>`;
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
  $("ovchip").style.display = OV.list.length ? "" : "none";
  $("ovchip").innerHTML = `◇ <b>${busy && !total ? "…" : total.toLocaleString()}</b>${busy && total ? " …" : ""}${ovSt.show ? "" : " ⊘"}`;
  $("ovfiles").innerHTML = OV.list.length ? OV.list.map((o, i) => {
    let st;
    if (o.state === "ready") st = `${o.objects.toLocaleString()}${T.objects}`;
    else if (o.state === "available") st = `${T.notloaded} · ${fmt(o.size)}<button class="lnk" onclick="ovLoadAt(${i})">${T.load}</button>`;
    else if (o.state === "error") st = `<span class="err">${esc(o.error || "error")}</span>`;
    else st = ovStep(o);
    return `<div class="ovf"><div class="ovn" title="${esc(o.name)}">${esc(o.name)}</div><div class="sub">${st}</div>
      <button class="x" title="${T.remove}" onclick="ovRemove(${i})">×</button></div>`;
  }).join("") : `<div class="sub">${T.none}</div>`;
  $("ovopts").style.display = ready.length ? "" : "none";
  $("ovA").checked = !!ovSt.a; $("ovD").checked = !!ovSt.d; $("ovFA").checked = !!ovSt.fa; $("ovFD").checked = !!ovSt.fd;
  $("ovShow").checked = !!ovSt.show; $("ovOp").value = ovSt.op; $("ovFO").value = ovSt.fo;
  const cls = new Map();
  for (const o of ready) for (const c of o.classes) {
    const e = cls.get(c.name); if (e) e.count += c.count; else cls.set(c.name, { color: c.color, count: c.count });
  }
  clsRender(cls);
  const s = OV.selected;
  anRender();
  $("ovsel").innerHTML = s ? `<div class="ovt">${T.selected}</div>
    <div><span class="sw" style="background:${s.color}"></span><b>${s.class ? esc(s.class) : T.unclassified}</b>
    · ${esc(T.types[s.type] || s.type)}${s.name ? " · " + esc(s.name) : ""}</div><div class="sub">${esc(s.overlay)}</div>
    <table>${s.props.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(fmtv(v))}</td></tr>`).join("")}</table>` : "";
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
  ovAdd(r); setPanel(true); ovUpdate();
}
function ovLoadAt(i) { const o = OV.list[i]; if (o && o.file) ovLoadPath(o.file, i); }
function ovRemove(i) {
  const o = OV.list[i]; if (!o) return;
  const mine = Object.values(ED.edits).some(e => e.oid === o.id) || ED.adds.some(a => a.oid === o.id);
  if (mine && !confirm(T.unsaved)) return;
  for (const k of Object.keys(ED.edits)) if (ED.edits[k].oid === o.id) delete ED.edits[k];
  ED.adds = ED.adds.filter(a => a.oid !== o.id); delete ED.lists[o.id]; if (ED.sel && ED.sel.startsWith(o.id + ":")) ED.sel = null;
  if (o.id) ovMark(OV.image, o.id, false); else if (o.file) ovMark(OV.image, "file:" + o.file, false);
  if (o.xhr) o.xhr.abort();
  OV.list.splice(i, 1); OV.selected = null; drawSel(); ovUpdate();
}
function ovUpload(file) {
  const p = OV.image;
  const o = { id: null, name: file.name, size: file.size, state: "uploading", pct: 0 };
  OV.list.push(o); setPanel(true); ovUpdate();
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
  $("ovpick").style.display = "flex"; $("pkpath").textContent = "/" + pkDir; $("pklist").innerHTML = `<div class="empty">${T.loading}</div>`;
  let r; try { r = await (await fetch("/api/list?ov=1&p=" + enc(pkDir))).json(); } catch (e) { r = { error: String(e) }; }
  if (r.error) { $("pklist").innerHTML = `<div class="empty err">${esc(r.error)}</div>`; return; }
  pkDir = r.path;
  const up = pkDir ? `<a onclick="ovPick(${esc(JSON.stringify(pkDir.split("/").slice(0, -1).join("/")))})">↰ ${T.up}</a>` : "";
  const ds = r.entries.filter(e => e.type === "dir"), fs = r.entries.filter(e => e.type === "geojson");
  $("pklist").innerHTML = up + ds.map(e => `<a onclick="ovPick(${esc(JSON.stringify(join(pkDir, e.name)))})">📁 ${esc(e.name)}</a>`).join("") +
    fs.map(e => `<a onclick="pickClose();ovLoadPath(${esc(JSON.stringify(join(pkDir, e.name)))})">◇ ${esc(e.name)}<span class="sub">${fmt(e.size)}</span></a>`).join("") +
    (fs.length ? "" : `<div class="empty">${T.pickempty}</div>`);
}
function pickClose() { $("ovpick").style.display = "none"; }

// clicking an object: ask the server what is there, outline it in yellow (like QuPath)
async function ovClick(pos) {
  if (!osd.world.getItemAt(0)) return;
  const item = osd.world.getItemAt(0), pt = item.viewerElementToImageCoordinates(pos);
  const hk = edHit([pt.x, pt.y]);                   // one changed here (drawn by the page, not the server)
  const bar = document.body.classList.contains("annot");     // with the toolbar out, the panel stays as it is
  if (hk) { if (!bar) setPanel(true); edSelect(hk, false); return; }
  if (!OV.key) { if (ED.sel) { ED.sel = null; anRender(); drawEdit(); } return; }
  const z = item.viewportToImageZoom(osd.viewport.getZoom(true)), key = OV.key, p = OV.image;
  let r = {};
  try { r = await (await fetch(`/api/ov/hit?p=${enc(p)}&s=${key}&x=${pt.x}&y=${pt.y}&t=${5 / z}`)).json(); } catch (e) {}
  if (OV.image !== p) return;
  OV.selected = r && r.rings ? r : null;
  ED.sel = OV.selected && !OV.selected.det && OV.selected.oid ? edKey(OV.selected.oid, OV.selected.fi) : null;
  if (ED.sel) { const k = ED.sel; edGeom(k).then(() => { if (ED.sel === k) drawEdit(); }); }
  if (OV.selected && !bar) setPanel(true);
  drawSel(); ovPanelRender(); drawEdit();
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
// ─── annotations: a list to show / hide each one, and editing like QuPath ─────────────
// Annotations being changed are hidden in the server's tiles and drawn here instead (SVG),
// so every change shows at once; "Save" writes them back into the GeoJSON file.
const ED = { cls: CONF.classes[0] || "", mine: store(localStorage, "peek.mycls") || [], redo: [], lists: {}, geo: {}, sel: null, tool: null, pts: [], drag: null, hover: null, space: false, hidden: new Set(),
             edits: {}, adds: [], undo: [], seq: 0, hash: null, busy: false };
const PC = () => window.polygonClipping;
const edKey = (oid, fi) => oid + ":" + fi;
const edIsAdd = k => k.startsWith("n:");
const edAdd = k => ED.adds.find(a => a.key === k);
const edDirty = () => Object.keys(ED.edits).length > 0 || ED.adds.length > 0;
function edReset() {
  Object.assign(ED, { lists: {}, geo: {}, sel: null, tool: null, pts: [], drag: null, hover: null, edits: {}, adds: [], undo: [], redo: [] });
  ED.hidden = new Set(); document.body.classList.remove("drawing"); drawEdit();
}
function edTab(t) {
  ovSt.tab = t; ovSave();
  document.querySelectorAll(".tabs [data-tab]").forEach(b => b.classList.toggle("on", b.dataset.tab === t));
  $("pane-ov").style.display = t === "ov" ? "" : "none"; $("pane-an").style.display = t === "an" ? "" : "none";
  if (t === "an") anRefresh();
}
document.querySelector(".tabs").addEventListener("click", e => { const b = e.target.closest("[data-tab]"); if (b) edTab(b.dataset.tab); });

// what the server should leave out: hidden ones, and the ones drawn here because they changed
function edExclude() {
  const x = {};
  const put = k => { if (edIsAdd(k)) return; const i = k.lastIndexOf(":"); (x[k.slice(0, i)] = x[k.slice(0, i)] || []).push(+k.slice(i + 1)); };
  ED.hidden.forEach(put); Object.keys(ED.edits).forEach(put);
  return x;
}
async function anRefresh() {
  const p = OV.image;
  for (const o of OV.list) {
    if (o.state !== "ready" || !o.annotations || ED.lists[o.id]) continue;
    ED.lists[o.id] = { rows: [], classes: [], loading: 1 };
    try { const r = await (await fetch(`/api/ov/anns?p=${enc(p)}&id=${enc(o.id)}`)).json(); if (OV.image !== p) return; ED.lists[o.id] = r.rows ? r : { rows: [], classes: [] }; }
    catch (e) { delete ED.lists[o.id]; }
  }
  anRender();
}
async function edGeom(k) {
  if (edIsAdd(k)) return { polys: edAdd(k).polys, lines: [], points: [] };
  if (k in ED.edits) return ED.edits[k].polys ? { polys: ED.edits[k].polys, lines: [], points: [] } : null;
  if (!ED.geo[k]) {
    const i = k.lastIndexOf(":");
    try { ED.geo[k] = await (await fetch(`/api/ov/geom?p=${enc(OV.image)}&id=${enc(k.slice(0, i))}&fi=${k.slice(i + 1)}`)).json(); } catch (e) { return null; }
  }
  return ED.geo[k];
}
const CLS_COLORS = { tumor: "#e0262b", tumour: "#e0262b", npc: "#e0262b", "not tumor": "#2f7bff", "not tumour": "#2f7bff",
  lymphoid: "#ff9d1c", stroma: "#1fb37a", epithelium: "#18c2e0", necrosis: "#3c3c46" };
const CLS_PAL = ["#ff9d1c", "#1fb37a", "#18c2e0", "#f2d024", "#e84fd0", "#8d6bff", "#9bd13a", "#ff7a59"];
function edColor(cls) {
  if (ovSt.c[cls]) return ovSt.c[cls];
  if (cls && CLS_COLORS[cls.toLowerCase()]) return CLS_COLORS[cls.toLowerCase()];
  for (const l of Object.values(ED.lists)) { const c = (l.classes || []).find(c => c.name === cls); if (c) return c.color; }
  for (const o of OV.list) { const c = (o.classes || []).find(c => c.name === cls); if (c) return c.color; }
  if (!cls) return "#ff3c3c";
  const i = CONF.classes.indexOf(cls);
  return CLS_PAL[(i >= 0 ? i : [...cls].reduce((h, c) => h * 31 + c.charCodeAt(0) >>> 0, 7)) % CLS_PAL.length];
}
// every annotation row: {key, oid, fi, cls, name, area, bbox, kind, state}
function edRows() {
  const out = [];
  for (const o of OV.list) {
    const l = ED.lists[o.id]; if (o.state !== "ready" || !l) continue;
    for (const r of l.rows) {
      const k = edKey(o.id, r.fi), e = ED.edits[k];
      const row = Object.assign({ key: k, oid: o.id, file: o.name, color: edColor(r.cls) }, r);
      if (e) Object.assign(row, e.polys ? { area: polyArea(e.polys), bbox: polyBox(e.polys), state: "edited" } : { state: "deleted" });
      if (e && e.cls !== undefined) { row.cls = e.cls; row.color = edColor(e.cls); }
      out.push(row);
    }
    for (const a of ED.adds.filter(a => a.oid === o.id))
      out.push({ key: a.key, oid: o.id, file: o.name, cls: a.cls, name: "", kind: "area", area: polyArea(a.polys), bbox: polyBox(a.polys), state: "new", color: edColor(a.cls) });
  }
  for (const a of ED.adds.filter(a => !a.oid))
    out.push({ key: a.key, oid: null, file: "", cls: a.cls, name: "", kind: "area", area: polyArea(a.polys), bbox: polyBox(a.polys), state: "new", color: edColor(a.cls) });
  return out;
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
function fmtArea(a) {
  if (mpp) { const um = a * mpp * mpp; return um >= 1e5 ? (um / 1e6).toFixed(um >= 1e7 ? 1 : 3) + " mm²" : Math.round(um).toLocaleString() + " µm²"; }
  return Math.round(a).toLocaleString() + " px²";
}
function edTargets() {
  const t = OV.list.filter(o => o.state === "ready").map(o => ({ id: o.id, name: o.name + (o.outline ? " · " + T.outlinefile : ""), ol: o.outline }));
  if (CONF.outlines) {                      // --outlines: that file first, made on the first save
    const i = t.findIndex(x => x.ol);
    if (i > 0) t.unshift(t.splice(i, 1)[0]);
    if (i < 0) t.unshift({ id: "", name: (current || "").replace(/(\.ome)?\.[^.]+$/i, "") + ".geojson · " + T.newfile });
  }
  return t.length ? t : [{ id: "", name: T.newfile }];
}
function anRender() {
  const rows = edRows(), n = Object.keys(ED.edits).length + ED.adds.length;
  $("andirty").textContent = n ? " •" + n : "";
  $("ancount").textContent = rows.length ? ` · ${rows.filter(r => !ED.hidden.has(r.key)).length}/${rows.length}` : "";
  const files = new Set(rows.map(r => r.oid));
  let h = "", last;
  for (const r of rows) {
    if (files.size > 1 && r.oid !== last) { h += `<div class="ang">${esc(r.file || T.newfile)}</div>`; last = r.oid; }
    const label = r.name || r.cls || T.unclassified;
    h += `<div class="anr${r.key === ED.sel ? " on" : ""}${r.state === "deleted" ? " del" : ""}" data-k="${esc(r.key)}">
      <input type="checkbox" data-vis="${esc(r.key)}" ${ED.hidden.has(r.key) ? "" : "checked"} ${r.state === "deleted" ? "disabled" : ""}>
      <span class="sw" style="background:${esc(r.color)}"></span><span class="cn" title="${esc(label)}">${esc(label)}</span>
      ${r.state ? `<span class="mk">${r.state === "deleted" ? T.deleted : "●"}</span>` : ""}
      <span class="cc">${r.state === "deleted" ? "" : r.kind === "area" ? fmtArea(r.area) : r.kind}</span></div>`;
  }
  $("anlist").innerHTML = h || `<div class="sub">${T.annone}</div>`;
  const tg = edTargets(), sel = $("antarget"), cur = sel.value;
  sel.innerHTML = tg.map(t => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
  if (tg.some(t => t.id === cur)) sel.value = cur;
  $("antarget-row").style.display = tg.length > 1 ? "" : "none";
  document.querySelector('#pane-an [data-act="save"]').disabled = !n || ED.busy;
  document.querySelector('#pane-an [data-act="discard"]').disabled = !n || ED.busy;
  document.querySelector('#pane-an [data-act="undo"]').disabled = !ED.undo.length || ED.busy;
  barRender(rows, n);
}
// the floating toolbar (top left): tools, classes, undo / redo, save
function edClasses() {                    // --classes first, then your own, then the ones in the files
  const out = [...CONF.classes];
  const add = c => { if (c && !out.includes(c)) out.push(c); };
  ED.mine.forEach(add);
  if (!CONF.classes.length) { for (const l of Object.values(ED.lists)) for (const c of l.classes || []) add(c.name); }
  return out;
}
function barRender(rows, n) {
  rows = rows || edRows(); n = n === undefined ? Object.keys(ED.edits).length + ED.adds.length : n;
  const r = rows.find(r => r.key === ED.sel), area = r && r.kind === "area" && r.state !== "deleted";
  document.querySelectorAll("#dbar [data-tool]").forEach(b => {
    const t = b.dataset.tool || null;
    b.classList.toggle("on", t === ED.tool);
    b.disabled = ["add", "sub", "split"].includes(t) && !area;
  });
  document.querySelector('#dbar [data-act="del"]').disabled = !r || r.state === "deleted";
  document.querySelector('#dbar [data-act="undo"]').disabled = !ED.undo.length || ED.busy;
  document.querySelector('#dbar [data-act="redo"]').disabled = !ED.redo.length || ED.busy;
  const sv = $("dsave"); sv.textContent = T.savelbl + (n ? " •" + n : ""); sv.disabled = !n || ED.busy; sv.classList.toggle("dirty", !!n);
  $("dcls").innerHTML = edClasses().map((c, i) => `<button class="${c === ED.cls ? "on" : ""}" data-cls="${esc(c)}" title="${esc(T.clskeys)}">
    ${i < 9 ? `<kbd>${i + 1}</kbd>` : ""}<span class="sw" style="background:${edColor(c)}"></span>${esc(c)}</button>`).join("");
  const t = ED.tool, msg = $("anmsg").textContent;
  $("dhint").innerHTML = (t === "poly" ? T.dpoly : t === "free" ? T.dfree : t === "split" ? T.dsplit : t ? T.dop : T.dsel) +
    (msg ? ` · <b>${esc(msg)}</b>` : "");
  $("drawbtn").classList.toggle("on", document.body.classList.contains("annot"));
}
function edBar(open) {
  open = open === undefined ? !document.body.classList.contains("annot") : open;
  document.body.classList.toggle("annot", open);
  if (!open) { ED.tool = null; ED.pts = []; $("dbar").classList.remove("adding"); }
  edChanged();
}
function edSetTool(t) {
  t = t || null;
  if (t && !PC()) { anMsg(T.needlib); return; }
  if (["add", "sub", "split"].includes(t) && !ED.sel) { anMsg(T.dnosel); return; }
  ED.tool = t; ED.pts = []; ED.drag = null; anMsg(""); edChanged();
}
function anMsg(t) { $("anmsg").textContent = t || ""; barRender(); }
$("anlist").addEventListener("click", e => {
  const v = e.target.dataset.vis;
  if (v !== undefined) { ED.hidden[e.target.checked ? "delete" : "add"](v); if (ED.sel === v && !e.target.checked) ED.sel = null; edChanged(); return; }
  const row = e.target.closest(".anr"); if (!row) return;
  edSelect(row.dataset.k, true);
});
async function edSelect(k, zoom) {
  ED.sel = k; OV.selected = null; drawSel(); anRender(); drawEdit();
  const r = edRows().find(r => r.key === k);
  if (zoom && r && r.bbox && isFinite(r.bbox[0])) {
    const item = osd.world.getItemAt(0), [x0, y0, x1, y1] = r.bbox, w = Math.max(x1 - x0, 50), hh = Math.max(y1 - y0, 50);
    osd.viewport.fitBounds(item.imageToViewportRectangle(x0 - w * 0.25, y0 - hh * 0.25, w * 1.5, hh * 1.5));
  }
  await edGeom(k); if (ED.sel === k) drawEdit();
}
const edState = () => JSON.stringify({ edits: ED.edits, adds: ED.adds, sel: ED.sel });
function edSnap() { ED.undo.push(edState()); if (ED.undo.length > 100) ED.undo.shift(); ED.redo = []; }
function edUndo(redo) {
  const from = redo ? ED.redo : ED.undo, to = redo ? ED.undo : ED.redo;
  const s = from.pop(); if (!s) return;
  to.push(edState());
  const o = JSON.parse(s); ED.edits = o.edits; ED.adds = o.adds; ED.sel = o.sel; ED.pts = [];
  if (["add", "sub", "split"].includes(ED.tool) && !ED.sel) ED.tool = null;
  OV.selected = null; drawSel(); edChanged();
}
function edChanged() {
  document.body.classList.toggle("drawing", !!ED.tool);
  ovLayerRefresh(); anRender(); drawEdit();
}
$("dadd").addEventListener("click", () => { $("dbar").classList.add("adding"); $("dnew").value = ""; $("dnew").focus(); });
$("dnew").addEventListener("keydown", e => {
  if (e.key === "Enter") {
    const c = e.target.value.trim();
    if (c) { if (!edClasses().includes(c)) { ED.mine.push(c); store(localStorage, "peek.mycls", ED.mine); } edUseClass(c); }
    $("dbar").classList.remove("adding"); e.target.blur();
  } else if (e.key === "Escape") { $("dbar").classList.remove("adding"); e.target.blur(); }
  e.stopPropagation();
});
$("dnew").addEventListener("blur", () => setTimeout(() => $("dbar").classList.remove("adding"), 150));
async function edAct(e) {
  const b = e.target.closest("button"); if (!b || b.disabled) return;
  if (b.dataset.cls !== undefined) { edUseClass(b.dataset.cls); return; }
  if (b.dataset.tool !== undefined) { edSetTool(b.dataset.tool); b.blur(); return; }
  const a = b.dataset.act;
  if (a === "del") edDelete();
  else if (a === "bar") edBar(true);
  else if (a === "close") edBar(false);
  else if (a === "redo") edUndo(true);
  else if (a === "undo") edUndo();
  else if (a === "discard") { edSnap(); ED.edits = {}; ED.adds = []; ED.sel = null; if (ED.tool !== "poly" && ED.tool !== "free") ED.tool = null; anMsg(""); edChanged(); }
  else if (a === "save") edSave();
  else if (a === "vall" || a === "vnone") { const rows = edRows(); if (a === "vall") ED.hidden.clear(); else rows.forEach(r => ED.hidden.add(r.key)); edChanged(); }
  b.blur();
}
$("pane-an").addEventListener("click", edAct);
$("dbar").addEventListener("click", edAct);
async function edUseClass(cls) {          // a class chip or 1–9: for new ones, and the selected one changes to it
  ED.cls = cls;
  const k = ED.sel, r = k && edRows().find(r => r.key === k);
  if (r && r.state !== "deleted" && r.cls !== cls) {
    if (edIsAdd(k)) { edSnap(); const a = edAdd(k); a.cls = cls; a.color = edColor(cls); }
    else {
      const g = await edGeom(k); if (!g || ED.sel !== k) return;
      edSnap();
      const i = k.lastIndexOf(":");
      ED.edits[k] = Object.assign(ED.edits[k] || { oid: k.slice(0, i), fi: +k.slice(i + 1), polys: g.polys }, { cls });
    }
    OV.selected = null; drawSel(); edChanged(); return;
  }
  anRender();
}
function edDelete() {
  const k = ED.sel; if (!k) return;
  edSnap();
  if (edIsAdd(k)) ED.adds = ED.adds.filter(a => a.key !== k);
  else { const i = k.lastIndexOf(":"); ED.edits[k] = { oid: k.slice(0, i), fi: +k.slice(i + 1), polys: null }; }
  ED.sel = null; OV.selected = null; drawSel();
  if (["add", "sub", "split"].includes(ED.tool)) ED.tool = null;
  edChanged();
}
// ── drawing on the image
function edPoint(pos) {
  const x = osd.viewport.getFlip() ? osd.viewport.getContainerSize().x - pos.x : pos.x;
  const p = osd.world.getItemAt(0).viewerElementToImageCoordinates(new OpenSeadragon.Point(x, pos.y));
  return [p.x, p.y];
}
function edZoom() { const it = osd.world.getItemAt(0); return it.viewportToImageZoom(osd.viewport.getZoom(true)); }
function edInstall() {
  osd.addHandler("canvas-press", e => {
    if (!ED.tool) return;
    const pan = ED.tool === "poly" || ED.space;
    if (!pan) e.preventDefaultAction = true;
    ED.drag = { start: e.position, pts: pan ? [] : [edPoint(e.position)], moved: false, pan };
  });
  osd.addHandler("canvas-drag", e => {
    if (!ED.tool) return;
    const d = ED.drag; if (!d) return;
    if (e.position.distanceTo(d.start) > 6) d.moved = true;
    if (d.pan) return;                                   // polygon or Space+drag: dragging moves the image
    e.preventDefaultAction = true;
    const last = d.pts[d.pts.length - 1], p = edPoint(e.position), z = edZoom();
    if (Math.hypot((p[0] - last[0]) * z, (p[1] - last[1]) * z) >= 3) d.pts.push(p);
    drawEdit();
  });
  osd.addHandler("canvas-release", e => {
    if (!ED.tool) return;
    const d = ED.drag; ED.drag = null; if (!d) return;
    if (d.pan) { if (d.moved || ED.space) return; }
    else e.preventDefaultAction = true;
    if (d.moved) { ED.pts = ED.pts.concat(d.pts); edFinish(); }
    else if (ED.tool !== "free") {
      const p = edPoint(e.position), z = edZoom(), last = ED.pts[ED.pts.length - 1];
      if (ED.pts.length >= 3 && ED.tool !== "split" && Math.hypot((p[0] - ED.pts[0][0]) * z, (p[1] - ED.pts[0][1]) * z) <= 8) { edFinish(); return; }
      if (!last || Math.hypot((p[0] - last[0]) * z, (p[1] - last[1]) * z) > 3) ED.pts.push(p);   // a double-click adds one point
      drawEdit();
    }
  });
  osd.addHandler("canvas-double-click", e => {
    if (ED.tool) { e.preventDefaultAction = true; edFinish(); }
    else if (osd.viewport.getFlip()) e.position.x = osd.viewport.getContainerSize().x - e.position.x;
  });
  $("osd").addEventListener("dblclick", e => { if (ED.tool && ED.pts.length) { e.preventDefault(); edFinish(); } });   // (not always raised above)
  osd.addHandler("canvas-click", e => { if (ED.tool) e.preventDefaultAction = true; });
  osd.addHandler("update-viewport", drawEdit);
  $("osd").addEventListener("mousemove", e => {
    if (!ED.tool || !ED.pts.length) return;
    const r = $("osd").getBoundingClientRect(); ED.hover = edPoint(new OpenSeadragon.Point(e.clientX - r.left, e.clientY - r.top)); drawEdit();
  });
}
const closeRing = r => (r.length && (r[0][0] !== r[r.length - 1][0] || r[0][1] !== r[r.length - 1][1])) ? r.concat([r[0]]) : r;
const roundPolys = ps => ps.map(poly => poly.map(r => r.map(([x, y]) => [Math.round(x * 100) / 100, Math.round(y * 100) / 100])));
function stripOf(line, w) {               // a thin band along the line, for cutting it in two
  const quads = [];
  for (let i = 1; i < line.length; i++) {
    const [ax, ay] = line[i - 1], [bx, by] = line[i], l = Math.hypot(bx - ax, by - ay); if (!l) continue;
    const ex = (bx - ax) / l * w, ey = (by - ay) / l * w, nx = -ey / 2, ny = ex / 2;          // reach a bit past each point
    quads.push([[[ax - ex + nx, ay - ey + ny], [bx + ex + nx, by + ey + ny], [bx + ex - nx, by + ey - ny], [ax - ex - nx, ay - ey - ny], [ax - ex + nx, ay - ey + ny]]]);
  }
  return quads.length > 1 ? PC().union(...quads) : quads;
}
async function edFinish() {
  const tool = ED.tool, pts = ED.pts; ED.pts = []; ED.hover = null;
  const need = tool === "split" ? 2 : 3;
  if (pts.length < need) { drawEdit(); return; }
  const pc = PC(); anMsg("");
  try {
    if (tool === "poly" || tool === "free") {
      const polys = roundPolys(pc.union([[closeRing(pts)]]));            // also untangles a self-crossing outline
      if (!polys.length) return;
      edSnap();
      const target = $("antarget").value || (edTargets()[0].id || null);
      const cls = ED.cls;
      const a = { key: "n:" + (++ED.seq), oid: target || null, polys, cls, color: edColor(cls) };
      ED.adds.push(a); ED.sel = a.key;
    } else {
      const k = ED.sel, g = k && await edGeom(k); if (!g || !g.polys.length) return;
      let res;
      if (tool === "add") res = pc.union(g.polys, [[closeRing(pts)]]);
      else if (tool === "sub") res = pc.difference(g.polys, [[closeRing(pts)]]);
      else res = pc.difference(g.polys, stripOf(pts, Math.max(0.5, 1.5 / edZoom())));
      res = roundPolys(res);
      if (tool === "split" && res.length < 2) { anMsg(T.splitmiss); return; }
      edSnap();
      let pieces = [res];
      if (tool === "split") pieces = res.map(p => [p]).sort((a, b) => polyArea(b) - polyArea(a));   // biggest piece keeps the original
      const keep = pieces[0];
      if (edIsAdd(k)) {
        const a = edAdd(k);
        if (!keep.length) { ED.adds = ED.adds.filter(x => x !== a); ED.sel = null; anMsg(T.emptyres); }
        else a.polys = keep;
        for (const p of pieces.slice(1)) ED.adds.push({ key: "n:" + (++ED.seq), oid: a.oid, polys: p, cls: a.cls, color: a.color });
      } else {
        const i = k.lastIndexOf(":"), oid = k.slice(0, i), fi = +k.slice(i + 1);
        ED.edits[k] = Object.assign(ED.edits[k] || {}, { oid, fi, polys: keep.length ? keep : null, g: 1 });
        if (!keep.length) { ED.sel = null; anMsg(T.emptyres); }
        const row = edRows().find(r => r.key === k), cls = ED.edits[k].cls;
        for (const p of pieces.slice(1)) ED.adds.push({ key: "n:" + (++ED.seq), oid, polys: p, cls: row ? row.cls : "", color: row ? row.color : "#ff9fd2", from: fi,
                                                         recls: cls !== undefined });
      }
    }
  } finally {
    if (["add", "sub", "split"].includes(ED.tool) && !ED.sel) ED.tool = null;     // the tool stays on for the next one
    OV.selected = null; drawSel(); edChanged();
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
  const shown = r => ovSt.show && ovSt.a && !ED.hidden.has(r.key) && !ovSt.h.includes(r.cls);
  const fill = ovSt.fa && ovSt.fo > 0 ? ovSt.fo * 0.75 : 0;
  let h = "";
  const draw = (k, polys, color) => { h += `<path d="${edPath(polys, m)}" fill="${color}" fill-opacity="${fill}" stroke="${color}" stroke-width="2" fill-rule="evenodd" opacity="${ovSt.op}"/>`; };
  const rows = new Map(edRows().map(r => [r.key, r]));
  for (const [k, e] of Object.entries(ED.edits)) if (e.polys) { const r = { key: k, cls: (rows.get(k) || {}).cls }; if (shown(r)) draw(k, e.polys, edColor(r.cls)); }
  for (const x of ED.adds) if (shown({ key: x.key, cls: x.cls })) draw(x.key, x.polys, edColor(x.cls));
  if (ED.sel) {
    const g = edIsAdd(ED.sel) ? edAdd(ED.sel) : ED.edits[ED.sel] || ED.geo[ED.sel];
    if (g && g.polys) h += `<path d="${edPath(g.polys, m)}" fill="none" stroke="#ffe14d" stroke-width="2.5" stroke-linejoin="round" fill-rule="evenodd"/>`;
    if (g && g.lines) for (const l of g.lines) h += `<path d="M${l.map(m.str).join("L")}" fill="none" stroke="#ffe14d" stroke-width="2.5"/>`;
  }
  const pts = ED.pts.concat(ED.drag && ED.drag.moved ? ED.drag.pts : []);
  if (ED.tool && pts.length) {
    const col = ED.tool === "sub" ? "#ff6b8b" : ED.tool === "add" ? "#7dffb0" : ED.tool === "split" ? "#ff9fd2" : edColor(ED.cls);
    const all = pts.concat(ED.hover && !(ED.drag && ED.drag.moved) ? [ED.hover] : []);
    const d = "M" + all.map(m.str).join("L") + (ED.tool === "split" ? "" : "Z");
    h += `<path d="${d}" fill="${ED.tool === "split" ? "none" : col}" fill-opacity=".15" stroke="${col}" stroke-width="2" stroke-dasharray="6 4"/>`;
    ED.pts.forEach(([x, y], idx) => { const [sx, sy] = m.xy(x, y); h += `<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="${!idx && ED.pts.length >= 3 && ED.tool !== "split" ? 5 : 3.5}" fill="${col}"/>`; });
  }
  svg.innerHTML = h;
}
// clicks: annotations changed here are found here; everything else is asked from the server
function edHit(pt) {
  let best = null;
  const test = (k, polys) => {
    let inside = false;
    for (const poly of polys) for (const r of poly)
      for (let i = 0, j = r.length - 1; i < r.length; j = i++)
        if ((r[i][1] > pt[1]) !== (r[j][1] > pt[1]) && pt[0] < (r[j][0] - r[i][0]) * (pt[1] - r[i][1]) / (r[j][1] - r[i][1]) + r[i][0]) inside = !inside;
    if (inside) { const ar = polyArea(polys); if (!best || ar < best.ar) best = { k, ar }; }
  };
  for (const [k, e] of Object.entries(ED.edits)) if (e.polys && !ED.hidden.has(k)) test(k, e.polys);
  for (const x of ED.adds) if (!ED.hidden.has(x.key)) test(x.key, x.polys);
  return best && best.k;
}
async function edSave() {
  if (!edDirty() || ED.busy) return;
  ED.busy = true; anMsg(T.saving); anRender();
  const groups = new Map();
  const geo = polys => polys.length === 1 ? { type: "Polygon", coordinates: polys[0] } : { type: "MultiPolygon", coordinates: polys };
  const grp = oid => groups.get(oid) || groups.set(oid, { edits: {}, add: [] }).get(oid);
  const rgb = c => [1, 3, 5].map(i => parseInt(c.slice(i, i + 2), 16));
  for (const e of Object.values(ED.edits)) {
    if (!e.polys) { grp(e.oid).edits[e.fi] = null; continue; }
    const x = {}; if (e.g) x.geometry = geo(e.polys);
    if (e.cls !== undefined) { x.cls = e.cls; x.color = rgb(edColor(e.cls)); }
    grp(e.oid).edits[e.fi] = x;
  }
  for (const a of ED.adds) grp(a.oid || "").add.push({ geometry: geo(a.polys), cls: a.cls, color: rgb(edColor(a.cls)), from: a.recls ? undefined : a.from });
  const p = OV.image, done = [];
  for (const [oid, g] of groups) {
    const o = OV.list.find(o => o.id === oid);
    try {
      const r = await fetch("/api/ov/save", { method: "POST", headers: { "Content-Type": "application/json" },
                                               body: JSON.stringify({ p, id: oid || null, edits: g.edits, add: g.add }) });
      if (OV.image !== p) return;
      if ((r.headers.get("Content-Type") || "").includes("geo+json")) {           // a file from this computer: download it
        const blob = await r.blob(), url = URL.createObjectURL(blob), link = document.createElement("a");
        link.href = url; link.download = o ? o.name : "annotations.geojson"; link.click(); setTimeout(() => URL.revokeObjectURL(url), 5000);
        done.push(T.downloaded + link.download);
        if (o) { ovMark(p, o.id, false); OV.list.splice(OV.list.indexOf(o), 1); }
        ovUpload(new File([blob], link.download));
      } else {
        const info = await r.json();
        if (!info.id) throw new Error(info.error || r.statusText);
        if (o) { const keep = { auto: o.auto, outline: o.outline };       // still the image's own / outline file
                 ovMark(p, o.id, false); Object.keys(o).forEach(k => delete o[k]); Object.assign(o, info, keep); }
        else OV.list.push(info);
        ovMark(p, info.id, true); done.push(T.savedto + info.name);
      }
      for (const k of Object.keys(ED.edits)) if (ED.edits[k].oid === oid) delete ED.edits[k];
      ED.adds = ED.adds.filter(a => (a.oid || "") !== oid);
      for (const k of [...ED.hidden]) if (k.startsWith(oid + ":")) ED.hidden.delete(k);
      for (const k of Object.keys(ED.geo)) if (k.startsWith(oid + ":")) delete ED.geo[k];
      delete ED.lists[oid];
    } catch (err) { done.push(T.savefail + (err.message || err)); }
  }
  ED.busy = false; ED.sel = null; ED.undo = []; ED.redo = [];
  if (["add", "sub", "split"].includes(ED.tool)) ED.tool = null;
  anMsg(done.join(" · ")); edChanged(); ovUpdate();
}
window.addEventListener("beforeunload", e => { if (edDirty()) { e.preventDefault(); e.returnValue = ""; } });
function edKeyDown(e) {                   // true when the key was for the annotation tools
  if (!current || ["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName)) return false;
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); edUndo(e.shiftKey); return true; }
  if (e.ctrlKey && e.key.toLowerCase() === "y") { e.preventDefault(); edUndo(true); return true; }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); edSave(); return true; }
  if (e.metaKey || e.ctrlKey || e.altKey) return false;
  if (ED.tool) {
    if (e.key === "Escape") { if (ED.pts.length) ED.pts = []; else ED.tool = null; edChanged(); return true; }
    if (e.key === "Enter") { edFinish(); return true; }
    if (e.key === "Backspace" && ED.pts.length) { ED.pts.pop(); drawEdit(); return true; }
  }
  if (e.key === "e") { edBar(); return true; }
  const bar = document.body.classList.contains("annot");
  if (bar && e.key === "m") { edSetTool(null); return true; }
  if (bar && e.key === "p") { edSetTool("poly"); return true; }
  if (bar && e.key === "l") { edSetTool("free"); return true; }
  const cl = edClasses();
  if (/^[1-9]$/.test(e.key) && cl[+e.key - 1] !== undefined) { edUseClass(cl[+e.key - 1]); return true; }
  if (ED.sel && (e.key === "Delete" || e.key === "Backspace")) { edDelete(); return true; }
  if (ED.sel && e.key === "Escape") { ED.sel = null; OV.selected = null; drawSel(); anRender(); drawEdit(); return true; }
  return false;
}
edTab(ovSt.tab || "ov");
ovPanelRender();
route();
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser(description="Dusk View tile server")
    ap.add_argument("--path", default=".")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--brand", default="Peek", help="name shown in the page header")
    ap.add_argument("--outlines", metavar="DIR", help="annotations of each image live in DIR/<image name>.geojson "
                    "(loaded with the image, new ones saved there); relative: inside --path")
    ap.add_argument("--classes", default="", help="classes offered for annotations, keys 1-9 in this order, e.g. Tumor,Stroma")
    ap.add_argument("--overlay", action="append", default=[], metavar="GEOJSON",
                    help="GeoJSON to show on the image (relative paths: next to the image first)")
    a = ap.parse_args()
    global BRAND
    BRAND = a.brand
    if Image is None:
        print("DUSK_VIEW_MISSING pillow", flush=True)
        sys.exit(3)
    path = os.path.abspath(os.path.expanduser(a.path))
    if not os.path.exists(path):
        print(f"DUSK_VIEW_ERROR no such file or folder: {path}", flush=True)
        sys.exit(2)
    app = App(path)
    if a.outlines:
        od = os.path.expanduser(a.outlines)
        app.outline_dir = os.path.realpath(od if os.path.isabs(od) else os.path.join(app.root, od))
        if os.path.exists(app.outline_dir) and not os.path.isdir(app.outline_dir):
            print(f"DUSK_VIEW_ERROR --outlines is not a folder: {app.outline_dir}", flush=True)
            sys.exit(2)
    app.classes = [c.strip() for c in a.classes.split(",") if c.strip()][:30]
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
        class Server(ThreadingHTTPServer):
            request_queue_size = 128          # browsers fire many tile requests at once
            daemon_threads = True
        srv = Server(("127.0.0.1", a.port), make_handler(app))
    except OSError as e:
        print(f"DUSK_VIEW_ERROR port {a.port} is not available: {e}", flush=True)
        sys.exit(4)
    note = "" if (openslide or tifffile) else " (no openslide/tifffile: whole-slide formats need them)"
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
