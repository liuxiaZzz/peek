<p align="center"><img src="peek.png" alt="" width="94"></p>
<h1 align="center">Peek</h1>
<p align="center"><strong>Explore and annotate whole-slide images on your Mac or PC.</strong><br>
Open a folder, stream tiles over SSH or share a workspace over HTTPS.</p>

<p align="center">
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.2.1/Peek-macOS-arm64.dmg"><img src="docs/download-mac.svg" alt="Download macOS Apple silicon" width="176"></a>
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.2.1/Peek-macOS-x86_64.dmg"><img src="docs/download-intel.svg" alt="Download macOS Intel" width="176"></a>
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.2.1/Peek-Windows-x64.exe"><img src="docs/download-windows.svg" alt="Download Windows x64" width="176"></a>
</p>
<p align="center"><a href="https://github.com/liuxiaZzz/peek/releases/tag/v2.2.1">2.2.1 · Release notes and checksums</a>　·　<a href="README.zh-CN.md">简体中文</a>　·　<a href="docs/guide.md">User guide</a></p>

![The gallery and the slide viewer in light and dark mode](docs/desktop.jpg)

## Open your first slide

1. **Install Peek.** On a Mac, open the disk image and drag **Peek** into **Applications**. On Windows, run the installer and open **Peek** from Start.
2. **Choose a folder.** Click **Open local folder** or press **⌘O** / **Ctrl+O**. Select your slides and click **Choose this folder**.
3. **Open the workspace.** Choose **View only** to explore, or select a separate folder for automatic GeoJSON saves. Double-click the Peek icon next time to find your recent workspaces.

Peek Desktop includes the local image engine and works offline. It requires macOS 13 or later, or Windows 10/11 x64 with the [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). These builds lack publisher signing and Apple notarization. Your system may warn you or block launch.

## Open a second window

Click **New Window** in the upper right, even before choosing a folder. Press **⌘N** on Mac or **Ctrl+N** on Windows. Each window can open a different local or remote workspace.

To compare slides in the same folder, click **Compare** and choose another slide in the window alongside it. **Shift-click Compare** to inspect two areas of the same slide at different zoom levels.

## Share a slide folder

Choose **Share via HTTPS** and select a folder. Create a view-only link, or choose **Allow annotations…** and select a separate folder for edits. Recipients can open the link in a browser.

Share the link privately. Anyone with the link and network access to the host can use its permissions. For campus workspaces, connect to the university VPN when off campus. [Network access, certificate checks and stopping a share](docs/guide.md#https-sharing)

## In the viewer

| To do this | Use |
| --- | --- |
| Go to a folder | In the gallery or viewer, press **⌘L** / **Ctrl+L** and enter a path on the current computer or server. |
| Resize panels | Drag a divider or double-click to reset it. Peek remembers each panel’s width. |
| Find a slide | Press **/** to search or filter by file type and annotation status. |
| Inspect an area | Scroll to zoom, drag to pan and press **0** to fit. |
| Browse slides | Step with **←** and **→**. Press **Esc** to return to the folder. |
| Trace a region | Press **E** for annotation tools and **P** for a polygon. Finish with **Enter**. |
| Locate a region | Press **O** and click a class or annotation name. The checkbox controls visibility independently. |
| Review measurements | Select a region to see its area and score when available. Expand **Details** for the original label and source. |
| Toggle layers | Press **H** for reference layers and **V** for your own annotations. |

Peek reads SVS, NDPI, MRXS, OME-TIFF and common image formats. When you open a server workspace, the server reads the slide and sends the visible tiles over SSH. Reference GeoJSON stays read-only. Store your work in a separate annotation folder.

<details>
<summary>See the workspace picker and full-size screenshots</summary>

![Recent workspaces](docs/workspaces.png)
![Gallery](docs/folder.jpg)
![Viewer](docs/viewer.jpg)

Screenshots use synthetic slides and sample annotations.
</details>

---

[Annotation and SSH guide](docs/guide.md) · [Build from source](desktop/README.md) · [Legacy CLI 1.7](docs/legacy.md) · [Apache 2.0](LICENSE)
