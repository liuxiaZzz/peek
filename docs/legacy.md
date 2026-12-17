# Peek · User guide

These instructions cover **Peek 1.7 for the browser and CLI**. [Peek Desktop 2.1](../README.md) uses a separate working annotation folder.

## Install

> This installer replaces the existing `peek` command. If you use Peek Web 2.x or an older desktop launcher, use the standalone desktop downloads to keep the launcher working.

On your own computer (macOS, Linux or Windows WSL), no sudo needed:

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.sh | bash
```

or

```bash
git clone https://github.com/liuxiaZzz/peek.git && peek/install.sh
```

**Windows** (PowerShell, no administrator needed):

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.ps1 | iex
```

Then open a new window and use `peek` the same way, in PowerShell or cmd. It uses the ssh that comes with Windows 10/11 (if it's missing: Settings → System → Optional features → *OpenSSH Client*), and reads your `C:\Users\you\.ssh\config`.

Nothing needs to be installed on the server except Python with a few common packages (see [Requirements](#requirements)).

## Use

```bash
peek gpu-server:/data/slides            # browse a folder on a server
peek gpu-server:/data/slides/a.ome.tif  # open one image
peek ~/Pictures/big.png                 # a local folder or image
```

`gpu-server` is anything `ssh` understands: a host from your `~/.ssh/config`, or `user@host`. Your browser opens automatically.

Use the sidebar to filter the current folder by image type or find images with matching GeoJSON files. Switch between thumbnails and a list, then sort by name or size. The sidebar keeps the last eight images opened in this tab. The view, sort order and light or dark appearance carry over to later sessions.

| In the browser | |
|---|---|
| `/` / `?` | focus the filename search / open keyboard shortcuts |
| Scroll / drag | zoom / pan |
| `+` / `-` | zoom in / out. Click the zoom percentage for actual size (100%) |
| ← / → | previous / next image in the filtered sort order |
| Esc | back to the folder |
| `0` / `f` | fit to window / full screen |
| `r` / `Shift-R` (`[` / `]`) | rotate 90° clockwise / counter-clockwise (fine ±5°, `{`/`}` ±1°, `Shift-0` reset) |
| `x` / `y` | flip horizontally (⇄) / vertically (⇅) |
| `b` / `i` | open **Display** / invert colors |
| ⌘-click (Ctrl-click) a thumbnail | open it in a new tab, e.g. to compare slides side by side |
| Browser back / forward | work as expected; refreshing keeps your place |

Slides with physical size information show µm per pixel and a scale bar. A minimap shows where you are.

Open **Display** (`b`) to adjust brightness, contrast, gamma and saturation. **Auto** stretches the visible pixels to the full brightness range. Double-click a slider to reset it. Use **Rotate & flip** for fine rotation and either flip axis. These controls leave the file unchanged. GeoJSON overlays stay aligned, retain their colors when the image is inverted, and save in the original pixel coordinates.

## GeoJSON overlays

Show annotations, cell detections or model results on top of the image, the way QuPath does: QuPath's *Export objects as GeoJSON*, CellViT / HoVer-Net / StarDist output, or any GeoJSON in image pixel coordinates.

```bash
peek gpu-server:/data/slides/a.svs cells.geojson   # open an image with one (next to it, or a full path)
```

There are three easier ways too:

- **By name:** a `.geojson` next to the image whose name starts with the image's (`a.geojson`, `a.svs.geojson`, `a_cells.geojson`) loads by itself. So does any `.geojson` in a folder named like the image, such as CellViT's `a/cell_detection/cells.geojson`. Images that have one show **GeoJSON** in the folder view.
- **Drag and drop:** drop a `.geojson` from your computer onto the image.
- **Overlays** (`o`): pick a file on the server or on your computer.

In the panel you can:

- show or hide annotations and detections;
- fill them, and set how strongly (*Fill strength* at 0 draws outlines only);
- change the opacity;
- hide classes or change their colors.

With many classes (score bins, `Tumor: Positive`-style derived classes …) there are a few helpers:

- **Filter box:** type to narrow the list.
- **All / None / Invert:** act on the classes the filter shows.
- **Groups:** classes that only differ by a number or a suffix are grouped, with one checkbox for the group.
- **Shift-click:** switch a whole range.
- **⌥-click (Alt-click):** see only that class or group; ⌥-click it again to bring everything back.
- **Sort:** by name (numbers in order) or by count.

Click an object to outline it in yellow and see its class and measurements.

### Editing annotations

Click **Annotate** or press `e` to open the annotation toolbar.

| | |
|---|---|
| **↖ Select** (`m`) | click an annotation to select it |
| **⬠ Polygon** (`p`) | a new annotation, point by point; click the first point, double-click or Enter to finish. Dragging still moves the image |
| **〰 Freehand** (`l`) | a new annotation: drag around it, release to finish (Space+drag moves the image) |
| **⊕ Add** · **⊖ Cut out** | draw an area to grow the selected annotation, or to cut a hole or a bite out of it |
| **✂ Split** | draw a line right across the selected annotation to cut it into separate ones |
| **🗑** (Delete) | delete the selected annotation |
| class buttons (`1`–`9`) | the class for new annotations; with one selected, changes its class. **＋** adds a class of your own |
| **↶ ↷** (⌘Z, ⇧⌘Z) · **Save** (⌘S) | undo, redo, save |

A tool stays on until you pick another, so you can draw one annotation after another; Esc goes back to Select. The **Annotations** tab of the panel lists every annotation with its class and area: tick one off to hide it, or click it to jump there. **Save** writes the changes into the GeoJSON file itself; the first time, the original is kept next to it as `.geojson.bak`. Other objects in the file are left exactly as they were. A file dropped in from your computer comes back as a download instead, and an image without a GeoJSON gets a new `name.annotations.geojson`.

For annotating many images in a row, keep the annotations in a folder of their own and name your classes:

```bash
peek gpu-server:/data/slides --outlines /data/annotations/round1 --classes "Tumor,Not tumor,Stroma,Necrosis"
```

- `--outlines DIR`: each image's annotations live in `DIR/<image name without extension>.geojson` (QuPath GeoJSON). The file loads with the image, new annotations go into it, and it is created on the first save. Images that have one are marked in the folder view. Moving to another image saves by itself; ⌘S saves at any time.
- `--classes A,B,…`: buttons for these classes, keys 1–9 in this order. The chosen class is used for new annotations, and pressing a key with an annotation selected changes its class.

`PEEK_OUTLINES` and `PEEK_CLASSES` do the same as the options.

| Key | |
|---|---|
| `o` | overlay panel |
| `e` | annotation toolbar |
| `h` | show / hide all overlays |
| `a` / `d` | annotations / detections |
| `Shift-F` | fill detections |
| click · Esc | select an object · deselect |

Your choices (fill, opacity, brightness …) are remembered for the next time you run `peek`.

The shapes are drawn on the server into transparent tiles, so a million cells stay smooth. Loading a file takes about 1 s per 30,000 cells. Overlays need `numpy` on the server (any environment with `tifffile` has it). Installing `orjson` makes large files load faster.

Press **Ctrl-C** in the terminal to stop. Closing the terminal stops it too, and the viewer on the server also exits by itself after 3 hours without use.

You can run several `peek`s at once (different folders or servers); each gets its own port.

## Requirements

**Your computer:** `bash`, `ssh`, a browser. That's it. On Windows: PowerShell and ssh, both built into Windows 10/11. To look at files on the Windows computer itself, it also needs Python with the packages below.

**The server** (or your computer, for local files) needs Python 3 with:

| Files | Packages |
|---|---|
| PNG, JPEG, plain TIFF | `pillow` |
| OME-TIFF, pyramidal TIFF | `pillow` `tifffile` `zarr` `imagecodecs` |
| `.svs` `.ndpi` `.mrxs` `.scn` … | `pillow` `openslide-python` `openslide-bin` |
| GeoJSON overlays | `numpy` (`orjson` optional, faster) |

`peek` looks through your conda environments and uses the one that has the most of these, so if you already have a pathology environment (CLAM, TRIDENT, CellViT, …) nothing needs installing. If something is missing it offers to install it, or you can run:

```bash
peek --setup gpu-server        # install the packages above on the server
```

For an externally managed Python, Peek creates a virtual environment at `~/.local/share/peek/venv` on Linux and macOS or `%LOCALAPPDATA%\Peek\venv` on Windows. If Debian or Ubuntu reports missing venv support, install the matching `python3-venv` package and retry. Existing virtual environments use their own pip.

Peek skips full-image and thumbnail decoding for single-level TIFFs with either dimension over 20,000 pixels. Convert these files to pyramidal TIFF before viewing.

To force a specific interpreter: `peek --python ~/miniconda3/envs/myenv/bin/python gpu-server:/data`.

## How it works

1. `peek` sends a small Python program ([`peek_server.py`](../peek_server.py)) over your ssh connection and runs it on the server. It is not installed there.
2. The program serves image tiles and the viewer page on **127.0.0.1 only** (not reachable from the network). `peek` forwards that port to your computer through the same ssh connection.
3. Your browser shows the tiles with [OpenSeadragon](https://openseadragon.github.io/). For pyramidal files (OME-TIFF, `.svs` …) each tile is read from the closest pyramid level, so zooming out never decodes the full-resolution image.

Tiles are re-encoded as JPEG (quality 82) for the browser: at 100% zoom they are within about 39 dB PSNR of the stored pixels, visually indistinguishable for most purposes.

## On a server already?

If you run `peek some/file` inside an ssh session, it prints the command to run on your own computer instead, since the browser is there.

## Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.sh | bash
```

or from a clone: `peek/uninstall.sh`. On Windows:

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.ps1 | iex
```

Python packages are left alone.

## License

Apache-2.0
