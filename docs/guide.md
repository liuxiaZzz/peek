# Peek · User guide

The commands below install **Peek Web and the CLI**. For the standalone desktop app, use the [desktop downloads](../README.md).

## Install

On your own computer (macOS, Linux or Windows WSL), no sudo needed:

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.sh | bash
```

or

```bash
git clone -b v2 https://github.com/liuxiaZzz/peek.git && peek/install.sh
```

**Windows** (PowerShell, no administrator needed):

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.ps1 | iex
```

Then open a new window and use `peek` the same way, in PowerShell or cmd. It uses the ssh that comes with Windows 10/11 (if it's missing: Settings → System → Optional features → *OpenSSH Client*), and reads your `C:\Users\you\.ssh\config`.

Nothing needs to be installed on the server except Python with a few common packages (see [Requirements](#requirements)).

## Use

In **Connect to Server**, enter `user@host` and the SSH port in its own field. Recent and pinned workspaces keep that port even if you leave SSH config unchanged. For older entries that lost the port, reconnect with the port once. If a name conflicts, use a different alias. For key-only servers, configure the private key in SSH or add it to your SSH agent.

```bash
peek                                                   # open pinned workspace, or pick server & browse folders interactively
peek --pin                                             # pick (or pass) a slides + annotations folder and fix it as the default
peek -l                                                # reopen your most recent workspace right away
peek gpu-server                                        # interactively browse folders on gpu-server
peek 'user@host#2222:/data/slides'                    # connect on a custom port
peek gpu-server:/data/slides -a /data/annotations      # browse slides on a server with auto-saved annotations
peek ~/Pictures/big.png                                # a local folder or image
```

- **Terminal CLI still works too:** run `peek` (opens Peek Web), `peek --cli` (terminal `fzf` / menu picker), `peek --pin` / `peek --unpin`, or `peek server:/slides -a /annotations`.

| In the browser | |
|---|---|
| Scroll / drag | zoom / pan |
| ← / → | previous / next image in the folder |
| Esc | back to the folder |
| `0` / `f` | fit to window / full screen |
| `r` / `Shift-R` (`[` / `]`) | rotate 90° clockwise / counter-clockwise (fine ±5°, `{`/`}` ±1°, `Shift-0` reset) |
| `x` / `y` | flip horizontally (⇄) / vertically (⇅) |
| `b` / `i` | brightness / contrast / angle panel (◐) · invert colors (◑) |
| ⌘-click (Ctrl-click) a thumbnail | open it in a new tab, e.g. to compare slides side by side |
| Browser back / forward | work as expected; refreshing keeps your place |

Slides with physical size information show µm per pixel and a scale bar. A minimap shows where you are.

**Display, rotation and flip**, like QuPath's view controls: ◐ (`b`) has sliders for brightness, contrast, gamma and saturation, **Auto** (stretch what is on screen to the full range), **Invert** (`i`, negative image colors), plus **Rotate & flip** (`r` / `Shift-R` for ±90°, `[` / `]` for ±5°, a `-180°…180°` angle slider, `x` horizontal flip ⇄, `y` vertical flip ⇅, `Shift-0` to reset). Only the display changes, not the file: GeoJSON overlays stay aligned with the rotated or flipped tissue, keep their colors when inverted, and annotations drawn on a rotated or flipped view are saved in the slide's true pixel coordinates.

## Reference overlays (`◇`) & working annotations (`✎`)

`peek` v2 strictly separates **read-only reference overlays (`◇`)** from your **single working annotation layer (`✎`)**, so inspecting model outputs can never accidentally corrupt reference files and your slide folders stay completely free of sidecar/backup clutter.

### 1. Read-only reference overlays (`◇ Overlays`, key `o` / `h`)

Show cell detections, model predictions, or external QuPath exports on top of the image — QuPath's *Export objects as GeoJSON*, CellViT / HoVer-Net / StarDist output, or any GeoJSON in image pixel coordinates:

```bash
peek gpu-server:/data/slides/a.svs cells.geojson   # open an image with a reference GeoJSON
```

Three ways to load reference overlays:

- **By name:** a `.geojson` next to the image whose name starts with the image's (`a.geojson`, `a.svs.geojson`, `a_cells.geojson`) loads automatically, as does any `.geojson` inside a folder named like the image (e.g. CellViT's `a/cell_detection/cells.geojson`). Slides with matching sidecars show **◇ GeoJSON** in the folder view.
- **Drag and drop:** drop a `.geojson` from your computer onto the image.
- **The ◇ panel** (`o`): pick a file on the server or on your computer.

In the **◇ Overlays** tab you can toggle regions/detections, adjust fill strength and opacity, filter/group/solo (`⌥-click`) classes, or recolor classes. Click any reference object to outline it in yellow and inspect its class and measurements — reference layers are **strictly read-only** (keys `1`–`9` and edit tools never modify them).

### 2. Single working annotation layer (`✎ Annotations`, key `e` / `v`)

Start `peek` with `-a` / `--annotations DIR` (or pick/create an annotations folder directly inside the **✎ Annotations** tab in your browser):

```bash
peek gpu-server:/data/slides -a /data/annotations/round1 --classes "Tumor,Not tumor,Stroma,Necrosis"
```

- **Clean directory layout:** each slide's working annotations live in `DIR/<slide_stem>.geojson` (standard QuPath `FeatureCollection` format, coordinates in original level-0 pixels). Slide image directories are never written to.
- **Hidden `.peek/` workspace metadata:** pre-session backups (`DIR/.peek/backups/<slide_stem>.geojson.bak`) and your project's classes & custom colors (`DIR/.peek/project.json`) live inside `DIR/.peek/`, so `DIR/*.geojson` contains **only** pure slide annotation files (if all shapes on a slide are deleted/undone, the empty `.geojson` is removed automatically). Once `--classes` (or UI class edits) are saved in `DIR/.peek/project.json`, future sessions load them automatically without needing `--classes`.
- **Auto-save + persistent Undo/Redo:** every drawn shape, boolean edit, deletion, or `1`–`9` class change **auto-saves** in the background (and flushes immediately when switching slides, closing the tab, or pressing `⌘S`). **Undo (`⌘Z`) and Redo (`⇧⌘Z`) keep working across auto-saves** on the current slide.

Press `e` (or ✎) for the floating annotation toolbar at the top left:

| | |
|---|---|
| **↖ Select** (`m`) | click a working annotation to select it (or click a reference object to inspect it) |
| **⬠ Polygon** (`p`) | draw point by point; click start point, double-click or Enter to finish. Dragging still pans |
| **〰 Freehand** (`l`) | drag around a region, release to finish & auto-save (`Space+drag` pans) |
| **⊕ Add** · **⊖ Cut out** | boolean-merge into or cut a hole/bite out of the selected working annotation |
| **✂ Split** | draw a line across the selected annotation to split it into separate annotations |
| **🗑** (Delete) | delete the selected working annotation |
| class buttons (`1`–`9`) | sets the active brush class; if a working annotation is selected, relabels it and auto-saves. **＋** adds a class to `.peek/project.json` |
| **↶ ↷** (`⌘Z`, `⇧⌘Z`) | undo / redo (persists across auto-saves) |

`PEEK_ANNOTATIONS` (or `PEEK_OUTLINES`) and `PEEK_CLASSES` set defaults via environment variables.

| Key | |
|---|---|
| `o` | sidebar panel (`◇ Overlays` / `✎ Annotations`) |
| `e` | floating annotation toolbar |
| `h` / `v` | show / hide reference overlays (`◇`) · working annotations (`✎`) |
| `a` / `d` / `Shift-F` | regions / detections / fill detections in reference overlays |
| `1`–`9` | select brush class (and relabel selected working annotation) |
| click · Esc | select an object · deselect / back to folder |

Your choices (fill, opacity, brightness …) are remembered for the next time you run `peek`.

The shapes are drawn on the server into transparent tiles, so a million cells stay smooth. Loading a file takes about 1 s per 30,000 cells. Overlays need `numpy` on the server (any environment with `tifffile` has it). Installing `orjson` makes large files load faster.

Press **Ctrl-C** in the terminal to stop. Closing the terminal stops it too, and the viewer on the server also exits by itself after 3 hours without use.

You can run several `peek`s at once (different folders or servers); each gets its own port.

## Sandboxed HTTPS share links (passwordless browser links for students & collaborators)

To share a specific batch of slides with students or collaborators on your campus/hospital network **without giving them an SSH account, installing Nginx, or requiring `root`**:

- **One click in Peek Desktop / Peek Web:** choose the slides folder and annotations folder (or *View only*), then click **Share HTTPS link…** (or click the 🔗 icon on any recent workspace). Peek launches a detached background HTTPS daemon on the server that stays online even after you close Peek, with one-click link copy, port switching, token rotation, and shutdown.
- **From the CLI:**
  ```bash
  peek --share gpu-server:/data/slides -a /data/annotations --classes "Tumor,Stroma"
  peek --shares gpu-server               # list active background HTTPS shares
  peek --unshare all gpu-server          # stop shares and invalidate links immediately
  ```
- **Strict directory sandbox:** the capability URL (`https://<server-ip>:8843/s/<random-token>`) logs authorized viewers straight into the viewer with an `HttpOnly; Secure` cookie while blocking unauthenticated requests (`403`). Slides are strictly read-only, the annotations folder cannot be changed, and server filesystem paths are hidden.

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
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/v2/uninstall.sh | bash
```

or from a clone: `peek/uninstall.sh`. On Windows:

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/uninstall.ps1 | iex
```

Python packages are left alone.

## License

Apache-2.0
