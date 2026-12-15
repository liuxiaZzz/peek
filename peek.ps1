# peek for Windows - zoom into huge images (whole-slide pathology, OME-TIFF, big PNG/JPEG)
# like in QuPath. Tiles are cut on the machine that has the files; you look at them in your browser.
#
#   peek                            interactive launcher (recent workspaces, or open new)
#   peek -l                         reopen the most recent workspace right away
#   peek server:/data/slides -a /data/annotations
#                                   browse slides on a server with auto-saved annotations
#   peek server:/data/a.ome.tif     open one image
#   peek server:/data/a.svs cells.geojson    ...with a read-only reference GeoJSON on top
#   peek C:\Pictures                a local folder or file
#   peek --setup [server]           install the Python packages it needs there (pip --user)
#
# Works in Windows PowerShell 5.1 and PowerShell 7, with the OpenSSH client built into
# Windows 10/11. install.ps1 puts a "peek" command on your PATH that runs this file.
# Kept ASCII-only: Windows PowerShell reads BOM-less files in the ANSI code page.
# https://github.com/liuxiaZzz/peek

$VERSION = '2.0.0'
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

  ${BLUE}peek$N                            interactive launcher (recent workspaces, or open new)
  ${BLUE}peek -l$N                         reopen your most recent workspace right away
  ${BLUE}peek server:/path/to/slides -a /path/to/annotations$N
                                  browse a server folder with auto-saved annotations
  ${BLUE}peek server:/path/to/image x.geojson$N   ...with read-only reference GeoJSON on top
  ${BLUE}peek C:\local\folder$N            a folder or image on this computer
  ${BLUE}peek --setup [server]$N           install the Python packages it needs (pip --user)

  server = anything ssh understands: a name from ~/.ssh/config, or user@host
  In the browser: scroll to zoom $DOT drag to pan $DOT r rotate $DOT x/y flip $DOT e annotate $DOT Ctrl-C here to stop

  Options: -a, --annotations DIR   save working annotations in DIR/<image>.geojson
                                   (backups & remembered classes stay in DIR/.peek/; alias: --outlines)
           --classes A,B,C         classes for keys 1-9 (remembered in DIR/.peek/project.json)
           -l, --last              reopen the most recent session
           -r, --recent            open the interactive recent-sessions picker
           -g, --geojson FILE      overlay a read-only reference GeoJSON
           --python PATH           use this Python interpreter on the target machine
           --no-open               don't open a browser, just print the URL
"@
}

# --- session history ---------------------------------------------------------------------
$CONF_DIR = if ($env:PEEK_CONFIG_DIR) { $env:PEEK_CONFIG_DIR } elseif ($env:APPDATA) { Join-Path $env:APPDATA 'peek' } else { Join-Path $HOME '.config/peek' }
$SESSIONS_FILE = Join-Path $CONF_DIR 'sessions.tsv'

function Rel-Age([long]$ts) {
  $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $d = $now - $ts
  if ($d -lt 60) { return 'just now' }
  if ($d -lt 3600) { return "$([int]($d / 60))m ago" }
  if ($d -lt 86400) { return "$([int]($d / 3600))h ago" }
  return "$([int]($d / 86400))d ago"
}

function Read-Sessions {
  if (-not (Test-Path -LiteralPath $SESSIONS_FILE)) { return @() }
  $rows = @()
  foreach ($line in [IO.File]::ReadAllLines($SESSIONS_FILE, [Text.Encoding]::UTF8)) {
    if (-not $line) { continue }
    $p = $line -split "`t", 4
    if ($p.Count -ge 2 -and $p[1]) {
      $ts = 0L; [void][long]::TryParse($p[0], [ref]$ts)
      $rows += [PSCustomObject]@{
        Ts      = $ts
        Target  = $p[1]
        Ann     = if ($p.Count -ge 3) { $p[2] } else { '' }
        Classes = if ($p.Count -ge 4) { $p[3] } else { '' }
      }
    }
  }
  return , $rows
}

function Write-Sessions($rows) {
  try {
    if (-not (Test-Path -LiteralPath $CONF_DIR)) { [void](New-Item -ItemType Directory -Path $CONF_DIR -Force) }
    [string[]]$lines = @($rows | Select-Object -First 50 | ForEach-Object { "$($_.Ts)`t$($_.Target)`t$($_.Ann)`t$($_.Classes)" })
    [IO.File]::WriteAllLines($SESSIONS_FILE, $lines, (New-Object Text.UTF8Encoding($false)))
  } catch {}
}

function Save-Session([string]$tgt, [string]$ann, [string]$cls) {
  if (-not $tgt) { return }
  $cleanT = $tgt -replace "`t", ' '
  $cleanA = $ann -replace "`t", ' '
  $cleanC = $cls -replace "`t", ' '
  $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $keep = @(Read-Sessions | Where-Object { -not ($_.Target -eq $cleanT -and $_.Ann -eq $cleanA) })
  $all = @([PSCustomObject]@{ Ts = $now; Target = $cleanT; Ann = $cleanA; Classes = $cleanC }) + $keep
  Write-Sessions $all
}

function Prompt-NewSession([string]$defT = '', [string]$defA = '', [string]$defC = '') {
  if (-not $defA) { $defA = $script:OUTLINES }
  if (-not $defC) { $defC = $script:CLASSES }
  Say ''
  Say "  $PINK${BOLD}Open workspace$N"
  $tp = if ($defT) { "  Folder or server:/path [$defT]" } else { '  Folder or server:/path' }
  $ans = (Read-Host $tp).Trim()
  $script:TARGET = if ($ans) { $ans } else { $defT }
  if (-not $script:TARGET) { Err 'no target given'; exit 1 }
  $ap = if ($defA) { "  Annotations folder [$defA] (optional, '-' to clear)" } else { '  Annotations folder (optional, Enter to skip)' }
  $ans = (Read-Host $ap).Trim()
  if ($ans -eq '-') { $script:OUTLINES = '' } elseif ($ans) { $script:OUTLINES = $ans } else { $script:OUTLINES = $defA }
  $cp = if ($defC) { "  Classes [$defC] (optional, '-' to clear)" } else { '  Classes (optional, e.g. Tumor,Not tumor)' }
  $ans = (Read-Host $cp).Trim()
  if ($ans -eq '-') { $script:CLASSES = '' } elseif ($ans) { $script:CLASSES = $ans } else { $script:CLASSES = $defC }
}

function Apply-SessionRow($r) {
  $script:TARGET = $r.Target
  if (-not $script:OUTLINES -and $r.Ann) { $script:OUTLINES = $r.Ann }
  if (-not $script:CLASSES -and $r.Classes) { $script:CLASSES = $r.Classes }
}

function Pick-Session {
  while ($true) {
    $rows = @(Read-Sessions)
    if ($rows.Count -eq 0) { Prompt-NewSession; return }
    $fzf = $null
    if (-not $env:PEEK_NO_FZF) {
      $c = Get-Command fzf -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
      if ($c) { $fzf = $c.Source }
    }
    if ($fzf) {
      $items = @()
      for ($k = 0; $k -lt $rows.Count; $k++) {
        $r = $rows[$k]; $age = Rel-Age $r.Ts
        $b = ''
        if ($r.Ann) { $b += "  [ann: $($r.Ann)]" }
        if ($r.Classes) { $b += "  [$($r.Classes)]" }
        $items += "$k`t$($r.Target)$b  ($age)"
      }
      $items += "new`t+ Open a new folder or server:/path ..."
      $out = @($items | & $fzf --height=45% --layout=reverse --border --delimiter="`t" --with-nth=2.. --prompt='peek > ' --header='Enter: open | Ctrl-E: edit | Ctrl-D: remove | Esc: quit' --expect=ctrl-e,ctrl-d)
      if ($LASTEXITCODE -ne 0 -or $out.Count -lt 2) { exit 0 }
      $key = $out[0]; $sel = ($out[1] -split "`t", 2)[0]
      if ($sel -eq 'new') { Prompt-NewSession; return }
      $idx = 0; if (-not [int]::TryParse($sel, [ref]$idx)) { exit 0 }
      if ($key -eq 'ctrl-d') {
        $keep = @(); for ($k = 0; $k -lt $rows.Count; $k++) { if ($k -ne $idx) { $keep += $rows[$k] } }
        Write-Sessions $keep; continue
      }
      if ($key -eq 'ctrl-e') { $r = $rows[$idx]; Prompt-NewSession $r.Target $r.Ann $r.Classes; return }
      Apply-SessionRow $rows[$idx]; return
    }
    Say "$PINK${BOLD}peek$N $MUTE$VERSION - Recent workspaces$N"
    for ($k = 0; $k -lt $rows.Count; $k++) {
      $r = $rows[$k]; $n = $k + 1; $age = Rel-Age $r.Ts
      $line = "  $PINK[$n]$N $BLUE$($r.Target)$N"
      if ($r.Ann) { $line += "  ${PINK}[ann: $($r.Ann)]$N" }
      if ($r.Classes) { $line += "  $MUTE[$($r.Classes)]$N" }
      $line += "  $MUTE($age)$N"
      Say $line
    }
    Say "  $PINK[n]$N + Open a new folder or server:/path ..."
    Dim '  (Enter = [1], e1 = edit #1, d1 = delete #1, q = quit)'
    $ch = (Read-Host '  Select [1]').Trim()
    if (-not $ch) { $ch = '1' }
    if ($ch -match '^[qQ]$') { exit 0 }
    if ($ch -match '^[nN]$') { Prompt-NewSession; return }
    if ($ch -match '^d(\d+)$') {
      $di = [int]$Matches[1] - 1
      $keep = @(); for ($k = 0; $k -lt $rows.Count; $k++) { if ($k -ne $di) { $keep += $rows[$k] } }
      Write-Sessions $keep; Say ''; continue
    }
    if ($ch -match '^e(\d+)$') {
      $ei = [int]$Matches[1] - 1
      if ($ei -ge 0 -and $ei -lt $rows.Count) { $r = $rows[$ei]; Prompt-NewSession $r.Target $r.Ann $r.Classes; return }
      Err 'invalid number'; continue
    }
    $si = 0
    if ([int]::TryParse($ch, [ref]$si) -and $si -ge 1 -and $si -le $rows.Count) {
      Apply-SessionRow $rows[$si - 1]; return
    }
    Err "invalid selection: $ch"
  }
}

# --- arguments ---------------------------------------------------------------------------
$PYTHON = "$env:PEEK_PYTHON"; $OPEN = $true; $SETUP = $false; $LAST = $false; $RECENT = $false
$TARGET = ''; $SETUP_HOST = ''
$OVERLAYS = @()
$OUTLINES = if ($env:PEEK_ANNOTATIONS) { "$env:PEEK_ANNOTATIONS" } else { "$env:PEEK_OUTLINES" }
$CLASSES = "$env:PEEK_CLASSES"
$argv = @($args)
for ($i = 0; $i -lt $argv.Count; $i++) {
  $a = [string]$argv[$i]
  switch -regex ($a) {
    '^(-h|--help|/\?)$' { Usage; exit 0 }
    '^(-V|--version)$'  { Say "peek $VERSION"; exit 0 }
    '^(-l|--last)$'     { $LAST = $true; break }
    '^(-r|--recent)$'   { $RECENT = $true; break }
    '^--python$'        { if ($i + 1 -ge $argv.Count) { Err '--python needs a path'; exit 1 }; $i++; $PYTHON = [string]$argv[$i]; break }
    '^--no-open$'       { $OPEN = $false; break }
    '^(-g|--geojson)$'  { if ($i + 1 -ge $argv.Count) { Err '--geojson needs a file'; exit 1 }; $i++; $OVERLAYS += [string]$argv[$i]; break }
    '^(-a|--annotations|--outlines)$' { if ($i + 1 -ge $argv.Count) { Err "$a needs a folder"; exit 1 }; $i++; $OUTLINES = [string]$argv[$i]; break }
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
$PICK_PY = 'PY=$PEEK_PY; if [ -z "$PY" ]; then best=-1; for p in "$HOME"/miniconda3/envs/*/bin/python "$HOME"/anaconda3/envs/*/bin/python "$HOME"/miniforge3/envs/*/bin/python "$HOME"/mambaforge/envs/*/bin/python "$HOME/miniconda3/bin/python3" "$HOME/anaconda3/bin/python3" "$HOME/miniforge3/bin/python3" "$HOME/mambaforge/bin/python3" "$(command -v python3)"; do [ -x "$p" ] || continue; sc=$("$p" -c "import importlib.util as u; f=u.find_spec; print((f(\"PIL\") is not None) * (1 + 4*(f(\"tifffile\") is not None and f(\"zarr\") is not None and f(\"numpy\") is not None) + 2*(f(\"openslide\") is not None)))" 2>/dev/null) || continue; [ "$sc" -gt "$best" ] && { best=$sc; PY=$p; }; [ "$sc" -ge 7 ] && break; done; fi; [ -n "$PY" ] || { echo "DUSK_VIEW_ERROR no python3 found"; exit 2; }'
$PACKAGES = 'pillow numpy tifffile imagecodecs zarr openslide-python openslide-bin'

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

function Setup([string]$h) {
  if ($h) {
    Need-Ssh
    Say "  ${PINK}Installing the Python packages peek needs on $h (only in your user folder)$N"
    $cmd = 'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; echo "-> $PY"; "$PY" -m pip install --user --upgrade ' + $PACKAGES
    return (Run-Remote $h $cmd)
  }
  $py = Pick-LocalPy
  if (-not $py) { Err 'no Python found on this computer. Install it from https://www.python.org or with conda.'; return 1 }
  Say "  ${PINK}Installing the Python packages peek needs on this computer (only in your user folder)$N"
  $rest = @(); if ($py.Count -gt 1) { $rest = $py[1..($py.Count - 1)] }
  & $py[0] @rest -m pip install --user --upgrade @($PACKAGES -split ' ') | Out-Host   # shown, not returned
  return $LASTEXITCODE
}

if ($SETUP) { exit (Setup $SETUP_HOST) }
if (-not (Test-Path -LiteralPath $SERVER)) { Err 'peek_server.py not found next to peek.ps1 - reinstall with install.ps1'; exit 1 }
if ($LAST) {
  $rows = @(Read-Sessions)
  if ($rows.Count -eq 0) { Err 'no recent peek sessions recorded yet'; exit 1 }
  Apply-SessionRow $rows[0]
} elseif ($RECENT -or -not $TARGET) {
  $interactive = $true
  try { $interactive = (-not [Console]::IsInputRedirected) -and (-not [Console]::IsOutputRedirected) } catch {}
  if ($interactive) { Pick-Session } else { Usage; exit 1 }
}
if (-not $TARGET) { Usage; exit 1 }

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
      Save-Session $shown $OUTLINES $CLASSES
      Ok "${BOLD}Viewing $shown$N"
      Say "    $url"
      if ($NOSLIDE) { Dim "  (no openslide/tifffile on ${WHERE}: PNG/JPEG work; slides need: peek --setup $HOSTNAME_)" }
      Dim "  scroll to zoom $DOT drag to pan $DOT r rotate $DOT x/y flip $DOT left/right next image $DOT Esc back $DOT Ctrl-C here to stop"
      Dim "  Overlays (read-only): matching .geojson loads by itself $DOT drop one onto the page $DOT o for the panel"
      if ($OUTLINES) { Dim "  Annotations (auto-saved): e $DOT $OUTLINES/<image>.geojson" }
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
      $yn = Read-Host '  Install them now with pip --user? [y/N]'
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
