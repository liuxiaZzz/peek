# Peek 2.2.1 · User guide

[简体中文](guide.zh-CN.md) · [Desktop downloads](../README.md) · [HTTPS sharing](#https-sharing) · [Peek Web and CLI](#peek-web-and-cli)

## Open a workspace

[Download Peek Desktop](../README.md) for macOS or Windows. Drag **Peek** into Applications on macOS, or run the installer and launch **Peek** from Start on Windows. The app includes a local image engine and HTTPS sharing. You can skip the command-line installation.

1. Choose **Open local folder** or **Connect to server**. For SSH, enter `user@host` and put the port in its own field.
2. Browse or paste the slide folder path on the selected machine. Click **Choose this folder**.
3. Choose **View only** or select a separate folder for automatic annotation saves. Click **Open workspace**.

Recent and pinned workspaces remember custom SSH ports even if you leave SSH config unchanged. For an older entry that lost its port, reconnect once with the port. If the alias is taken, choose another. For a server that requires keys, specify your private key in SSH config or add it to your SSH agent.

## Open and compare windows

Click **New Window** in the upper right to start with a fresh workspace. You can do this from the home screen, folder picker, gallery or viewer. On macOS, press **⌘N** or right-click Peek in the Dock and choose **New Window**. On Windows, press **Ctrl+N**.

- **Compare two slides.** Open the first slide and click **Compare**. Pick another slide in the window that opens beside it.
- **Compare two regions.** Shift-click **Compare** to open the same slide again. Pan and zoom each view independently.
- **Open from the gallery.** Command-click a thumbnail on Mac or Ctrl-click it on Windows to open it beside the gallery.

Press **⌘W** or **Ctrl+W** to close the active window. The other windows stay open. On Mac, choose **Window → Arrange Side by Side** to tile two existing windows.

## Navigate the viewer

| Action | Control |
|---|---|
| Find a slide or go to a folder | `/` to search, `⌘L` / `Ctrl+L` to enter a path in Desktop |
| Adjust a sidebar | Drag its divider or double-click to reset the width |
| Zoom and pan | Scroll and drag |
| Previous / next slide | `←` / `→` |
| Cancel drawing, clear selection or return to the folder | `Esc` |
| Fit to window / full screen | `0` / `f` |
| Rotate | `r` / `Shift+R` for ±90°, `[` / `]` for ±5°, `{` / `}` for ±1° |
| Flip horizontally / vertically | `x` / `y`, then `Shift+0` to reset orientation |
| Display controls / invert colors | `b` / `i` |
| Compare slides in a browser | ⌘-click or Ctrl-click a thumbnail to open a new tab |

The minimap shows your position. Calibrated slides also show a scale bar and µm per pixel. Use the display panel to adjust brightness, contrast, gamma, saturation and rotation. **Auto** stretches the visible range. Inversion preserves overlay colors. Rotation and flipping affect the view only. Peek saves annotations in the slide's original full-resolution pixel coordinates.

## Overlays and annotations

Press `o` to open the sidebar. **Overlays** shows read-only references. **Annotations** shows your editable shapes and their save status. Press `h` to toggle all references or `v` to toggle working annotations.

### Locate a region

Click a class name or its target icon in **Overlays** to center and highlight an object. Click again to advance within the class, or Shift-click to go back. In **Annotations**, click an individual region to locate it. Checkboxes control visibility separately, so you can locate a hidden region without changing the checkboxes.

Expand **Ranked regions** to sort visible references by score, area or name. The list shows up to 500 regions. For very large detection layers, select an object directly on the slide.

Both tabs show the selected object's **Area** and **Score** when available. A row labeled `#4 Tumor | 91.4k um2 | score 0.997` shows **#4 Tumor**, **91,400 µm²** and **0.997** in the selection panel. Open **Details** for the original labels, filename and other measurements.

- Peek prefers GeoJSON measurements, then object properties and values explicitly labeled in the text. A missing score stays blank. A score of zero appears as `0.000`.
- For a polygon without a physical area measurement, Peek calculates its area from the outline and slide calibration. Uncalibrated slides show px².
- To edit a reference polygon, choose **Copy to annotations** and select a save folder if prompted. Changes apply to the copy. View-only HTTPS links omit this action.

### Load reference overlays

Use GeoJSON in image pixel coordinates, such as QuPath's *Export objects as GeoJSON* or output from CellViT, HoVer-Net or StarDist.

- For `a.svs`, place `a.geojson`, `a.svs.geojson` or `a_cells.geojson` alongside the slide. Peek also finds files such as `a/cell_detection/cells.geojson` in a matching subfolder.
- Drop a GeoJSON file onto the image or use **Sources** in **Overlays** to select a file on your computer or server.
- In **Style**, adjust opacity, fill and visibility. Use `a`, `d` and `Shift+F` to toggle regions, detections and detection fill. Filter classes, click a color to change it, or Option-click / Alt-click a checkbox to isolate a class or group.

### Draw and save

Choose an annotation folder in the workspace or the **Annotations** tab. Press `e` to show the drawing toolbar.

| Tool | How to use it |
|---|---|
| Select (`m`) | Click a working annotation to select it or a reference object to inspect it. |
| Polygon (`p`) | Click each vertex. Click the starting point, double-click or press Enter to finish. Drag to pan. |
| Freehand (`l`) | Drag around a region and release to finish. Hold Space and drag to pan. |
| Add / Cut out / Split | Extend the selected region, remove part of it or draw a line across it to create separate annotations. |
| Delete | Press Delete or Backspace to remove the selected working annotation. |
| Classes (`1`–`9`) | Select a drawing class or relabel the selected working annotation. Use **+** to add a class. |
| Undo / redo | `⌘Z` / `⇧⌘Z` on macOS, `Ctrl+Z` / `Ctrl+Shift+Z` on Windows and Linux. |

Peek saves edits automatically. Undo and redo remain available on the current slide across saves. Use `⌘S` / `Ctrl+S` to save immediately. Check the save status before closing the viewer.

If another person edits the same file, **Reload** loads the version on disk and discards your unsaved changes. **Overwrite** replaces their version with yours. Coordinate before choosing either action.

| Inside the annotation folder | Contents |
|---|---|
| `<slide_stem>.geojson` | QuPath-compatible FeatureCollection. Peek removes the file when no features remain. |
| `.peek/project.json` | Class names and colors for later sessions |
| `.peek/backups/<slide_stem>.geojson.bak` | Backup of an existing file before the first edit in a session |

## HTTPS sharing

1. Choose **Share via HTTPS**, select this computer or an SSH server, then enter the slides folder. You can also share a recent workspace or the one open in the viewer.
2. For viewing, click **Create view-only link**. To allow edits, choose **Allow annotations…**, select an annotation folder and click **Create editable link**.
3. Check the permission and open **More options** to confirm the folder paths. Sharing includes slide subfolders. Choose **Copy link** and send the full link privately. Recipients open it in a browser.

**For campus use**, ask off-campus recipients to connect to the university VPN first. Their device needs network access to the host and port in the link. **More options** lets you select another address if available or change the port. The share runs on the machine storing the slides and needs a direct connection, separate from your SSH session.

Peek listens on all IPv4 interfaces by default. It does not enforce campus membership or VPN use. For campus-only access, ask your administrator to restrict the sharing port to approved campus and VPN networks. The default certificate is self-signed. If the browser warns about it, verify the certificate with your administrator before proceeding.

**Protect the link.** Anyone who can reach the service and has the link can use the granted permissions without signing in. An editable link allows changes to saved annotations. If a link leaks, choose **More options → Reset link**. To end access, open **Shares** on the home screen and choose **Stop share** for that entry. Closing the window may leave sharing active.

## Peek Web and CLI

These optional tools use a browser. The installers run under your account. On macOS, Linux or WSL, run the following command in a terminal.

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.sh | PEEK_BRANCH=main bash
```

From a clone, run `PEEK_BRANCH=main bash install.sh` in the repository root. On Windows, use PowerShell.

```powershell
$env:PEEK_BRANCH = 'main'
Invoke-RestMethod https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.ps1 | Invoke-Expression
```

Open a new terminal after installation. On Windows, `peek` works in PowerShell or Command Prompt. For SSH, install **OpenSSH Client** in Windows Optional Features if needed. Peek reads `%USERPROFILE%\.ssh\config`.

```bash
peek                                          # Open Peek Web on a graphical desktop
peek --cli                                    # Use the terminal workspace picker
peek --pin                                    # Choose a default workspace
peek --unpin                                  # Clear the default
peek -l                                       # Reopen the most recent workspace
peek gpu-server                               # Browse a server
peek 'user@host#2222:/data/slides'            # Specify the SSH port
peek ~/Pictures/big.png                       # Open a local image
peek gpu-server:/data/slides/a.svs cells.geojson
peek gpu-server:/data/slides -a /data/annotations --classes "Tumor,Not tumor,Stroma,Necrosis"
```

Use `-a` / `--annotations` for the annotation folder. Ctrl+C stops a foreground viewing session. Multiple viewers can run on separate ports.

The CLI accepts defaults from `PEEK_ANNOTATIONS` (also `PEEK_OUTLINES`) and `PEEK_CLASSES`. **Check these before sharing.** A configured annotation folder can grant write access with `peek --share DIR`. The `--share --last` shortcut ignores saved write access unless you pass `-a`.

```bash
peek --share --last                             # Reuse the last slide path with view-only access
peek --share gpu-server:/data/slides -a /data/annotations
peek --shares gpu-server                        # List links and IDs
peek --unshare ID gpu-server                    # Replace ID with the share to stop
```

## Requirements

Peek Desktop needs no additional software to read local images or generate a sharing certificate. SSH servers and computers running Peek Web or the CLI need Python 3 with the packages for your file types.

| Files or feature | Packages |
|---|---|
| PNG, JPEG, plain TIFF | `pillow` |
| OME-TIFF, pyramidal TIFF | `pillow` `tifffile` `zarr` `imagecodecs` |
| SVS, NDPI, MRXS, SCN | `pillow` `openslide-python` `openslide-bin` |
| GeoJSON overlays | `numpy` and optionally `orjson` for faster parsing |
| HTTPS certificate generation on the sharing host | OpenSSL or the Python `cryptography` package |

Peek checks available Python and Conda environments. If packages are missing, use the installation prompt or run `peek --setup gpu-server` for the image packages. To select an interpreter, run `peek --python ~/miniconda3/envs/myenv/bin/python gpu-server:/data`.

On externally managed Python installations, Peek creates a virtual environment under `~/.local/share/peek/venv` on Linux and macOS or `%LOCALAPPDATA%\Peek\venv` on Windows. If Debian or Ubuntu reports missing venv support, install the matching `python3-venv` package and retry.

For a single-level TIFF with either dimension over 20,000 pixels, Peek skips full-image and thumbnail decoding. Convert it to a pyramidal TIFF before viewing.

## How SSH viewing works

For ordinary SSH viewing, Peek sends [the Python viewer](../peek_server.py) to the server and runs it on `127.0.0.1`. SSH forwards that port to your computer. Run `peek` on the computer where you want to view the slides. HTTPS shares start a separate background service on the host.

[OpenSeadragon](https://openseadragon.github.io/) displays tiles from the closest available pyramid level. Peek renders reference overlays as transparent tiles and encodes image tiles as JPEG.

## Uninstall Peek Web and the CLI

Stop active shares first. The following scripts leave installed Python packages in place.

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.sh | bash
```

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.ps1 | Invoke-Expression
```

## License

[Apache-2.0](../LICENSE)
