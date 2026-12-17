# peek for Windows - zoom into huge images (whole-slide pathology, OME-TIFF, big PNG/JPEG)
# like in QuPath. Tiles are cut on the machine that has the files; you look at them in your browser.
#
#   peek server:/data/slides        browse a folder on a server (any host from ~/.ssh/config)
#   peek server:/data/a.ome.tif     open one image
#   peek server:/data/a.svs cells.geojson    ...with a GeoJSON on top (QuPath export, CellViT, ...)
#   peek C:\Pictures                a local folder or file
#   peek --setup [server]           install the Python packages it needs there (uses a private venv on managed systems)
#
# Works in Windows PowerShell 5.1 and PowerShell 7, with the OpenSSH client built into
# Windows 10/11. install.ps1 puts a "peek" command on your PATH that runs this file.
# Kept ASCII-only: Windows PowerShell reads BOM-less files in the ANSI code page.
# https://github.com/liuxiaZzz/peek

$VERSION = '1.7.0'
$SERVER = Join-Path $PSScriptRoot 'peek_server.py'

# --- look -------------------------------------------------------------------------------
$vt = $false
try { $vt = [bool]$Host.UI.SupportsVirtualTerminal } catch {}
if ($env:NO_COLOR) { $vt = $false }
$E = [char]27
function Rgb($c) { if ($vt) { "$E[38;2;${c}m" } else { '' } }
$PINK = Rgb '228;139;180'; $BLUE = Rgb '122;162;255'; $MUTE = Rgb '127;132;163'; $ROSE = Rgb '217;100;127'
$BOLD = ''; $N = ''
if ($vt) { $BOLD = "$E[1m"; $N = "$E[0m" }
$CHECK = '+'; $DOT = '-'
if ($vt) { $CHECK = [string][char]0x2713; $DOT = [string][char]0x00B7 }

function Say($s) { [Console]::Out.WriteLine($s) }
function Ok($s)  { Say "  $PINK$CHECK$N $s" }
function Dim($s) { Say "  $MUTE$s$N" }
function Err($s) { [Console]::Error.WriteLine("  $ROSE!$N $s") }

function Usage {
  Say @"
$PINK${BOLD}peek$N $MUTE$VERSION$N - zoom into huge images like in QuPath, tiles cut where the files are

  ${BLUE}peek server:/path/to/folder$N     browse a folder on a server in your browser
  ${BLUE}peek server:/path/to/image$N      open one image (.svs .ndpi .mrxs .ome.tif .tif .png .jpg ...)
  ${BLUE}peek server:/path/to/image x.geojson$N   ...with GeoJSON shapes on top, like QuPath
  ${BLUE}peek C:\local\folder$N            a folder or image on this computer
  ${BLUE}peek --setup [server]$N           install the Python packages it needs (uses a private venv on managed systems)

  server = anything ssh understands: a name from ~/.ssh/config, or user@host
  In the browser: scroll to zoom $DOT drag to pan $DOT left/right previous/next $DOT Esc back to the folder
  GeoJSON: a .geojson named like the image loads by itself; or drop one onto the page, or o
  Here: Ctrl-C to stop (closing the window stops it too).

  Options: --python PATH   use this Python on the other side
           --no-open       don't open a browser, just print the URL
           -g, --geojson FILE   overlay this GeoJSON (on the same machine as the image;
                                relative paths are looked for next to the image first)
           --outlines DIR  annotations of each image live in DIR/<image name>.geojson: loaded
                           with the image, new ones saved there (on the image's machine);
                           or set PEEK_OUTLINES
           --classes A,B,C classes to annotate with, keys 1-9 in this order; or set PEEK_CLASSES
"@
}

# --- arguments ---------------------------------------------------------------------------
$PYTHON = "$env:PEEK_PYTHON"; $OPEN = $true; $SETUP = $false; $TARGET = ''; $SETUP_HOST = ''
$OVERLAYS = @(); $OUTLINES = "$env:PEEK_OUTLINES"; $CLASSES = "$env:PEEK_CLASSES"
$argv = @($args)
for ($i = 0; $i -lt $argv.Count; $i++) {
  $a = [string]$argv[$i]
  switch -regex ($a) {
    '^(-h|--help|/\?)$' { Usage; exit 0 }
    '^(-V|--version)$'  { Say "peek $VERSION"; exit 0 }
    '^--python$'        { if ($i + 1 -ge $argv.Count) { Err '--python needs a path'; exit 1 }; $i++; $PYTHON = [string]$argv[$i]; break }
    '^--no-open$'       { $OPEN = $false; break }
    '^(-g|--geojson)$'  { if ($i + 1 -ge $argv.Count) { Err '--geojson needs a file'; exit 1 }; $i++; $OVERLAYS += [string]$argv[$i]; break }
    '^--outlines$'      { if ($i + 1 -ge $argv.Count) { Err '--outlines needs a folder'; exit 1 }; $i++; $OUTLINES = [string]$argv[$i]; break }
    '^--classes$'       { if ($i + 1 -ge $argv.Count) { Err '--classes needs a list like Tumor,Stroma'; exit 1 }; $i++; $CLASSES = [string]$argv[$i]; break }
    '^--setup$'         { $SETUP = $true
                          if ($i + 1 -lt $argv.Count -and -not ([string]$argv[$i + 1]).StartsWith('-')) { $i++; $SETUP_HOST = [string]$argv[$i] }
                          break }
    '^-'                { Err "unknown option: $a"; Usage; exit 1 }
    default {
      if ($TARGET) {
        if ($a -match '\.(geo)?json$') { $OVERLAYS += $a }
        else { Err "one image or folder at a time ($TARGET, $a)"; exit 1 }
      } else { $TARGET = $a }
    }
  }
}

# Shell snippet that sets $PY to the best Python on the server: Pillow is required;
# tifffile+zarr (OME-TIFF / pyramidal TIFF) and openslide (.svs .ndpi .mrxs ...) add points.
# conda envs are searched too, so an existing analysis env is reused. (Same as in peek.)
$PICK_PY = 'PY=$PEEK_PY; if [ -z "$PY" ]; then best=-1; for p in "$HOME/.local/share/peek/venv/bin/python" "$HOME"/miniconda3/envs/*/bin/python "$HOME"/anaconda3/envs/*/bin/python "$HOME"/miniforge3/envs/*/bin/python "$HOME"/mambaforge/envs/*/bin/python "$HOME/miniconda3/bin/python3" "$HOME/anaconda3/bin/python3" "$HOME/miniforge3/bin/python3" "$HOME/mambaforge/bin/python3" "$(command -v python3)"; do [ -x "$p" ] || continue; sc=$("$p" -c "import importlib.util as u; f=u.find_spec; print((f(\"PIL\") is not None) * (1 + 4*(f(\"tifffile\") is not None and f(\"zarr\") is not None and f(\"numpy\") is not None) + 2*(f(\"openslide\") is not None)))" 2>/dev/null) || continue; [ "$sc" -gt "$best" ] && { best=$sc; PY=$p; }; [ "$sc" -ge 7 ] && break; done; fi; [ -n "$PY" ] || { echo "DUSK_VIEW_ERROR no python3 found"; exit 2; }'
$PACKAGES = 'pillow numpy tifffile imagecodecs zarr openslide-python openslide-bin'
# Same setup on this PC and over SSH. A managed Python cannot install to
# --user (PEP 668), and a virtual environment must install without --user.
$INSTALL_SCRIPT = @'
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
'@
# The remote command reader accepts a single line.
$INSTALL_CODE = "import base64;exec(base64.b64decode('$([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($INSTALL_SCRIPT)))'))"


# A Windows command line is limited to 32k characters, too short for the viewer itself, so
# the server's shell reads two lines from ssh's input instead: a shell command, then the
# viewer program (base64). The viewer then watches that input and exits when it closes,
# i.e. when this window or the connection goes away.
$REMOTE = 'exec sh -c ''read -r l; eval "$l"'''
$BOOT = 'import sys,os,base64,threading as t;c=sys.stdin.readline();t.Thread(target=lambda:(sys.stdin.read(),os._exit(0)),daemon=True).start();exec(compile(base64.b64decode(c),"peek_server","exec"))'

function Q([string]$s) { "'" + $s.Replace("'", "'\''") + "'" }   # single-quote for the server's shell

function WinArg([string]$s) {   # quote one argument for a Windows command line
  if ($s -ne '' -and $s -notmatch '[\s"]') { return $s }
  $o = '"'; $bs = 0
  foreach ($ch in $s.ToCharArray()) {
    if ($ch -eq '\') { $bs++; continue }
    if ($ch -eq '"') { $o += ('\' * (2 * $bs + 1)) + '"' } else { $o += ('\' * $bs) + $ch }
    $bs = 0
  }
  $o + ('\' * (2 * $bs)) + '"'
}

function New-Proc([string]$exe, [string[]]$argList, [bool]$capture) {
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $exe
  $psi.Arguments = (@($argList) | ForEach-Object { WinArg $_ }) -join ' '
  $psi.UseShellExecute = $false
  $psi.RedirectStandardInput = $true
  if ($capture) {
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8; $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  }
  [Diagnostics.Process]::Start($psi)
}

$SSH = ''
function Need-Ssh {
  $c = Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $c) {
    Err 'ssh was not found. Windows 10/11 have it built in: Settings > System > Optional features >'
    Err 'Add a feature > "OpenSSH Client". Then open a new window and try again.'
    exit 1
  }
  $script:SSH = $c.Source
}

function Run-Remote([string]$h, [string]$cmd) {   # run a shell command on a server, output shown here
  $p = New-Proc $SSH @('-T', '-o', 'ClearAllForwardings=yes', $h, $REMOTE) $false
  $p.StandardInput.Write($cmd + "`n"); $p.StandardInput.Close()
  $p.WaitForExit(); $p.ExitCode
}

# Python on this computer, for local files: the env with the most of the packages wins.
$LOCALPY = $null
function Pick-LocalPy {
  if ($PYTHON) { return , @($PYTHON) }
  $cands = @()
  $peekPy = if ([Environment]::OSVersion.Platform -eq 'Win32NT') {
    Join-Path $env:LOCALAPPDATA 'Peek\venv\Scripts\python.exe'
  } else { Join-Path $HOME '.local/share/peek/venv/bin/python' }
  if (Test-Path -LiteralPath $peekPy -PathType Leaf) { $cands += , @($peekPy) }
  foreach ($base in 'miniconda3', 'anaconda3', 'miniforge3', 'mambaforge') {
    $root = Join-Path $HOME $base
    foreach ($pat in 'envs\*\python.exe', 'python.exe', 'envs/*/bin/python', 'bin/python3') {
      Get-ChildItem -Path (Join-Path $root $pat) -ErrorAction SilentlyContinue | ForEach-Object { $cands += , @($_.FullName) }
    }
  }
  $c = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { $cands += , @($c.Source, '-3') }
  foreach ($n in 'python', 'python3') {
    $c = Get-Command $n -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { $cands += , @($c.Source) }
  }
  $code = "import importlib.util as u; f=u.find_spec; print((f('PIL') is not None) * (1 + 4*(f('tifffile') is not None and f('zarr') is not None and f('numpy') is not None) + 2*(f('openslide') is not None)))"
  $best = -1; $pick = $null
  foreach ($c in $cands) {
    $rest = @(); if ($c.Count -gt 1) { $rest = $c[1..($c.Count - 1)] }
    $sc = $null
    try { $sc = & $c[0] @rest -c $code 2>$null | Select-Object -Last 1 } catch {}
    $n = 0
    if (-not [int]::TryParse("$sc", [ref]$n)) { continue }
    if ($n -gt $best) { $best = $n; $pick = $c }
    if ($n -ge 7) { break }
  }
  return , $pick
}

function Get-RemoteSetup {
  'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; exec "$PY" -c ' + (Q $INSTALL_CODE) + ' ' + $PACKAGES
}

function Setup([string]$h) {
  if ($h) {
    Need-Ssh
    Say "  ${PINK}Installing the Python packages peek needs on $h (only in your user folder)$N"
    return (Run-Remote $h (Get-RemoteSetup))
  }
  $py = Pick-LocalPy
  if (-not $py) { Err 'no Python found on this computer. Install it from https://www.python.org or with conda.'; return 1 }
  Say "  ${PINK}Installing the Python packages peek needs on this computer (only in your user folder)$N"
  $rest = @(); if ($py.Count -gt 1) { $rest = $py[1..($py.Count - 1)] }
  & $py[0] @rest -c $INSTALL_CODE @($PACKAGES -split ' ') | Out-Host   # shown, not returned
  return $LASTEXITCODE
}

if ($SETUP) { exit (Setup $SETUP_HOST) }
if (-not $TARGET) { Usage; exit 1 }
if (-not (Test-Path -LiteralPath $SERVER)) { Err 'peek_server.py not found next to peek.ps1 - reinstall with install.ps1'; exit 1 }

# server:path, but not C:\path
$HOSTNAME_ = ''; $TPATH = $TARGET
if (-not (Test-Path -LiteralPath $TARGET) -and $TARGET -match '^([^:/\\]{2,}):(.*)$') {
  $HOSTNAME_ = $Matches[1]; $TPATH = $Matches[2]; if (-not $TPATH) { $TPATH = '.' }
}
if (-not $HOSTNAME_) {
  if (-not (Test-Path -LiteralPath $TPATH)) { Err "no such file or folder: $TPATH"; exit 1 }
  $TPATH = (Resolve-Path -LiteralPath $TPATH).ProviderPath
}
$WHERE = 'this computer'; if ($HOSTNAME_) { $WHERE = $HOSTNAME_ }

# overlays live where the image is: drop a "server:" in front, make local paths absolute
$OVARGS = ''; $OVLOCAL = @()
foreach ($o in $OVERLAYS) {
  if ($HOSTNAME_) {
    if ($o.StartsWith("${HOSTNAME_}:")) { $o = $o.Substring($HOSTNAME_.Length + 1) }
    $OVARGS += ' --overlay ' + (Q $o)
  } else {
    if (-not (Test-Path -LiteralPath $o -PathType Leaf)) { Err "no such GeoJSON file: $o"; exit 1 }
    $OVLOCAL += '--overlay', (Resolve-Path -LiteralPath $o).ProviderPath
  }
}
# where annotations live and which classes are offered: passed on to the viewer
if ($OUTLINES) {
  if ($HOSTNAME_) {
    if ($OUTLINES.StartsWith("${HOSTNAME_}:")) { $OUTLINES = $OUTLINES.Substring($HOSTNAME_.Length + 1) }
    $OVARGS += ' --outlines ' + (Q $OUTLINES)
  } else {
    $OUTLINES = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OUTLINES)   # absolute; may not exist yet
    $OVLOCAL += '--outlines', $OUTLINES
  }
}
if ($CLASSES) {
  if ($HOSTNAME_) { $OVARGS += ' --classes ' + (Q $CLASSES) } else { $OVLOCAL += '--classes', $CLASSES }
}

if ($HOSTNAME_) { Need-Ssh; $B64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($SERVER)) }
else {
  $LOCALPY = Pick-LocalPy
  if (-not $LOCALPY) { Err 'no Python found on this computer. Install it from https://www.python.org or with conda.'; exit 1 }
}

function Free-Port {
  $l = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
  $l.Start(); $p = $l.LocalEndpoint.Port; $l.Stop(); $p
}

function Open-Url($u) {
  if (-not $OPEN) { return }
  try {
    if ($IsMacOS) { & open $u } elseif ($IsLinux) { & xdg-open $u *> $null } else { Start-Process $u }
  } catch {}
}

$P = $null; $outT = $null; $errT = $null; $ERRS = New-Object System.Collections.Generic.List[string]

function Start-Viewer([int]$port) {
  $script:ERRS.Clear()
  if ($HOSTNAME_) {
    $script:P = New-Proc $SSH @('-T', '-o', 'ServerAliveInterval=30', '-o', 'LogLevel=ERROR',
                                '-L', "${port}:127.0.0.1:${port}", $HOSTNAME_, $REMOTE) $true
    $line = 'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; exec "$PY" -u -c ' + (Q $BOOT) +
            " --port $port --brand Peek --path " + (Q $TPATH) + $OVARGS
    $script:P.StandardInput.Write($line + "`n" + $B64 + "`n"); $script:P.StandardInput.Flush()
  } else {
    $pre = @(); if ($LOCALPY.Count -gt 1) { $pre = $LOCALPY[1..($LOCALPY.Count - 1)] }
    $script:P = New-Proc $LOCALPY[0] (@($pre) + @('-u', $SERVER, '--port', "$port", '--brand', 'Peek', '--path', $TPATH) + $OVLOCAL) $true
  }
  $script:outT = $script:P.StandardOutput.ReadLineAsync()
  $script:errT = $script:P.StandardError.ReadLineAsync()
}

function Pump {   # new output lines from the viewer; its errors are kept in $ERRS
  $got = @()
  while ($script:outT -and $script:outT.IsCompleted) {
    $l = $null; try { $l = $script:outT.Result } catch {}
    if ($null -eq $l) { $script:outT = $null; break }
    $got += $l; $script:outT = $script:P.StandardOutput.ReadLineAsync()
  }
  while ($script:errT -and $script:errT.IsCompleted) {
    $l = $null; try { $l = $script:errT.Result } catch {}
    if ($null -eq $l) { $script:errT = $null; break }
    $script:ERRS.Add($l); $script:errT = $script:P.StandardError.ReadLineAsync()
  }
  return $got
}

function Stop-Viewer {
  if ($script:P) {
    try { $script:P.StandardInput.Close() } catch {}
    try { if (-not $script:P.HasExited) { $script:P.Kill() } } catch {}
    $script:P = $null
  }
}

$NOSLIDE = $false
function Wait-Ready {   # the viewer's first status line, or '' if it died / took too long
  $deadline = (Get-Date).AddSeconds(90)
  while ((Get-Date) -lt $deadline) {
    foreach ($l in (Pump)) {
      if ($l -match '^DUSK_VIEW_NO_OPENSLIDE') { $script:NOSLIDE = $true }
      if ($l -match '^DUSK_VIEW_(READY|MISSING|ERROR)') { return $l.Trim() }
    }
    if ($script:P.HasExited -and -not $script:outT) { return '' }
    Start-Sleep -Milliseconds 100
  }
  ''
}

function Show-Errors {
  $lines = @($ERRS | Where-Object { $_ -notmatch 'Address already in use|cannot listen to port|Could not request local forwarding|^bind' })
  if ($lines.Count -gt 6) { $lines = $lines[-6..-1] }
  foreach ($l in $lines) { [Console]::Error.WriteLine("    $l") }
}

$keys = $false
$enc = $null
try {
  try { $enc = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
  while ($true) {
    $state = ''
    foreach ($attempt in 1, 2) {
      $PORT = Free-Port
      Dim "starting the viewer on $WHERE ..."
      Start-Viewer $PORT
      $state = Wait-Ready
      if ($state -match '^DUSK_VIEW_ERROR.*port' -and $attempt -eq 1) { Stop-Viewer; continue }
      break
    }

    if ($state -match '^DUSK_VIEW_READY') {
      $url = "http://localhost:$PORT/"
      $shown = $TPATH; if ($HOSTNAME_) { $shown = "${HOSTNAME_}:$TPATH" }
      Ok "${BOLD}Viewing $shown$N"
      Say "    $url"
      if ($NOSLIDE) { Dim "  (no openslide/tifffile on ${WHERE}: PNG/JPEG work; slides need: peek --setup $HOSTNAME_)" }
      Dim "  scroll to zoom $DOT drag to pan $DOT r rotate $DOT x/y flip $DOT left/right next image $DOT Esc back $DOT Ctrl-C here to stop"
      Dim "  GeoJSON: named like the image -> loads by itself $DOT drop one onto the page $DOT o for the overlay panel"
      if ($OUTLINES) { Dim "  Annotate: e $DOT saved in $OUTLINES/<image>.geojson" }
      Open-Url $url
      # Ctrl-C is read as a key here, so the viewer is stopped cleanly (and cmd.exe does not
      # ask "Terminate batch job?" afterwards)
      try { [Console]::TreatControlCAsInput = $true; $keys = $true } catch {}
      $stop = $false
      while (-not $stop) {
        [void](Pump)
        if ($P.HasExited -and -not $outT) { break }
        if ($keys) {
          try {
            while ([Console]::KeyAvailable) {
              $k = [Console]::ReadKey($true)
              if (($k.Modifiers -band [ConsoleModifiers]::Control) -and $k.Key -eq [ConsoleKey]::C) { $stop = $true }
            }
          } catch { $keys = $false }
        }
        Start-Sleep -Milliseconds 150
      }
      if (-not $stop) { Err 'the connection to the viewer ended'; Show-Errors; exit 1 }
      exit 0
    }
    elseif ($state -match '^DUSK_VIEW_MISSING') {
      Stop-Viewer
      Err "$WHERE is missing Python packages: $($state -replace '^DUSK_VIEW_MISSING ', '')"
      $yn = Read-Host '  Install them now with pip? [y/N]'
      if ($yn -notmatch '^[yY]') { exit 1 }
      if ((Setup $HOSTNAME_) -ne 0) { exit 1 }
      if (-not $HOSTNAME_) { $LOCALPY = Pick-LocalPy }
      continue
    }
    elseif ($state -match '^DUSK_VIEW_ERROR') { Err ($state -replace '^DUSK_VIEW_ERROR ', ''); exit 1 }
    else { Err 'the viewer did not start:'; Show-Errors; exit 1 }
  }
}
finally {
  Stop-Viewer
  if ($keys) { try { [Console]::TreatControlCAsInput = $false } catch {} }
  if ($enc) { try { [Console]::OutputEncoding = $enc } catch {} }
}
