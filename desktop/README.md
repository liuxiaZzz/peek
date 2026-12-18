# Building Peek Desktop

Run these commands from the repository root on the `main` branch. Build on each target platform with a clean 64-bit Python 3.12 environment. The [package workflow](../.github/workflows/desktop.yml) is the tested build sequence.

## Shared engine

```sh
python -m pip install -r desktop/requirements.txt
python desktop/build_core.py output
python desktop/notices.py output
```

Use a fresh output directory for each build. The build downloads the two JavaScript libraries pinned in [peek_server.py](../peek_server.py) and checks their SHA-256 hashes before embedding them. For offline builds, add `--js path/to/cache` with copies of `openseadragon.min.js` and `polygon-clipping.umd.min.js`.

The local service uses a private loopback port. Its parent keeps the input pipe open until the last window closes. Each window finishes pending saves before closing. Comparison windows share the viewer process and SSH connection until the last window using them closes. The CLI and Peek Web use a separate process and configuration file for their running service.

## Opening windows and comparing slides

Choose **New Window** in the upper right to open an independent workspace at any time, even before choosing a folder. You can also press Command-N on macOS or Ctrl-N on Windows. On macOS, right-click Peek in the Dock and choose **New Window**. Command-W or Ctrl-W closes the active window.

Choose **Compare** to open the current folder alongside a slide, then pick a second slide. Shift-click **Compare** to see two regions of the same slide at independent zoom levels. From the gallery, Command-click a thumbnail on macOS or Ctrl-click it on Windows to open it alongside the gallery.

## macOS

Use the Xcode command line tools on the target architecture.

```sh
bash desktop/mac/build.sh output release
PEEK_CONFIG_DIR="$(mktemp -d)" output/Peek.app/Contents/MacOS/Peek --smoke-test
```

The app uses AppKit and WKWebView. The build script applies an ad hoc signature and verifies the disk image. Public distribution with a verified publisher requires separate Developer ID signing and notarization.

## Windows x64

Use Windows PowerShell with .NET Framework 4.8, WebView2 Runtime and Inno Setup 6.3 or later. The build script verifies the downloaded WebView2 SDK package.

```powershell
.\desktop\windows\build.ps1 -OutputDir output
.\desktop\windows\package.ps1 -InputDir output -OutputDir release
Start-Process .\output\Peek.exe -ArgumentList '--smoke-test' -Wait -PassThru
```

## Offline regression test

Install Playwright after packaging. Run the test against an actual package. It creates a temporary home and sample images, blocks external page requests and checks that the service exits when its parent closes the input pipe.

```sh
python -m pip install playwright
python -m playwright install chromium
python tests/desktop_core.py output/core/peek-core
```

Use `output\core\peek-core.exe` on Windows. To regenerate the three application icons from [app-icon.svg](../docs/app-icon.svg), run `python desktop/icons.py` with the same Playwright installation.
