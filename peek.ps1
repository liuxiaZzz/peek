# peek for Windows - zoom into huge images (whole-slide pathology, OME-TIFF, big PNG/JPEG)
# like in QuPath. Tiles are cut on the machine that has the files; you look at them in your browser.
#
#   peek                            open pinned workspace, or pick server & browse folders interactively
#   peek --pin                      pick (or pass) a slides + annotations folder and fix it as default
#   peek --unpin                    clear the pinned default workspace
#   peek -l                         reopen the most recent workspace right away
#   peek server                     browse folders on `server` interactively
#   peek server:/data/slides -a /data/annotations
#                                   browse slides on a server with auto-saved annotations
#   peek C:\Pictures                a local folder or file
#   peek --setup [server]           install the Python packages it needs there (uses a private venv on managed systems)
#
# Works in Windows PowerShell 5.1 and PowerShell 7, with the OpenSSH client built into
# Windows 10/11. install.ps1 puts a "peek" command on your PATH that runs this file.
# Kept ASCII-only: Windows PowerShell reads BOM-less files in the ANSI code page.
# https://github.com/liuxiaZzz/peek

$VERSION = '2.2.0'
$SERVER = Join-Path $PSScriptRoot 'peek_server.py'
$HUB_HTML = Join-Path $PSScriptRoot 'peek_hub.html'
$NO_WIN = $false; $DESKTOP = $false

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

  ${BLUE}peek$N                            open Peek Web in a browser window
  ${BLUE}peek --cli$N                      use the terminal workspace picker instead of Peek Web
  ${BLUE}peek --pin$N                      pick (or pass) a slides + annotations folder and fix it as default
  ${BLUE}peek -l$N                         reopen your most recent workspace right away
  ${BLUE}peek server$N                     interactively browse folders on a server from ~/.ssh/config
  ${BLUE}peek server:/path/to/slides -a /path/to/annotations$N
                                  browse a server folder with auto-saved annotations
  ${BLUE}peek C:\local\folder$N            a folder or image on this computer
  ${BLUE}peek --setup [server]$N           install the Python packages it needs (uses a private venv on managed systems)

  server = a name from ~/.ssh/config, user@host, or user@host#port
  In the browser: scroll to zoom $DOT drag to pan $DOT r rotate $DOT x/y flip $DOT e annotate $DOT Ctrl-C here to stop

  Options: -a, --annotations DIR   save working annotations in DIR/<image>.geojson
                                   (backups & remembered classes stay in DIR/.peek/; alias: --outlines)
           --classes A,B,C         classes for keys 1-9 (remembered in DIR/.peek/project.json)
           --pin / --unpin         fix a default workspace for bare 'peek' / clear the fixed default
           --share DIR [--port N]  share slides over HTTPS until stopped (-a enables annotation)
           --share --last          share the last slides folder without reusing write access
           --shares [server]       list active links
           --unshare ID|all [server]  stop sharing
           -l, --last              reopen the most recent session
           -r, --recent            open the interactive workspace picker (even when --pin is active)
           -g, --geojson FILE      overlay a read-only reference GeoJSON
           --python PATH           use this Python interpreter on the target machine
           --no-open               don't open a browser, just print the URL
"@
}

# --- session history, pinned workspace & interactive server/folder browser ----------------
$CONF_DIR = if ($env:PEEK_CONFIG_DIR) { $env:PEEK_CONFIG_DIR } elseif ($env:APPDATA) { Join-Path $env:APPDATA 'peek' } else { Join-Path $HOME '.config/peek' }
$SESSIONS_FILE = Join-Path $CONF_DIR 'sessions.tsv'
$PINNED_FILE = Join-Path $CONF_DIR 'pinned.tsv'

function Rel-Age([long]$ts) {
  $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $d = $now - $ts
  if ($d -lt 60) { return 'just now' }
  if ($d -lt 3600) { return "$([int]($d / 60))m ago" }
  if ($d -lt 86400) { return "$([int]($d / 3600))h ago" }
  return "$([int]($d / 86400))d ago"
}

function Free-Port {
  $l = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
  $l.Start(); $p = $l.LocalEndpoint.Port; $l.Stop(); $p
}

function Read-Sessions {
  if (-not (Test-Path -LiteralPath $SESSIONS_FILE)) { return @() }
  $rows = New-Object System.Collections.Generic.List[object]
  foreach ($line in [IO.File]::ReadAllLines($SESSIONS_FILE, [Text.Encoding]::UTF8)) {
    if (-not $line) { continue }
    $p = $line -split "`t", 4
    if ($p.Count -ge 2 -and $p[1]) {
      $ts = 0L; [void][long]::TryParse($p[0], [ref]$ts)
      $rows.Add([PSCustomObject]@{
        Ts      = $ts
        Target  = $p[1]
        Ann     = if ($p.Count -ge 3) { $p[2] } else { '' }
        Classes = if ($p.Count -ge 4) { $p[3] } else { '' }
      })
    }
  }
  return $rows.ToArray()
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

function Save-Pinned([string]$tgt, [string]$ann, [string]$cls) {
  if (-not $tgt) { return }
  try {
    if (-not (Test-Path -LiteralPath $CONF_DIR)) { [void](New-Item -ItemType Directory -Path $CONF_DIR -Force) }
    $line = "$($tgt -replace "`t", ' ')`t$($ann -replace "`t", ' ')`t$($cls -replace "`t", ' ')"
    [IO.File]::WriteAllLines($PINNED_FILE, [string[]]@($line), (New-Object Text.UTF8Encoding($false)))
  } catch {}
}

function Load-Pinned {
  if (-not (Test-Path -LiteralPath $PINNED_FILE)) { return $false }
  try {
    $lines = [IO.File]::ReadAllLines($PINNED_FILE, [Text.Encoding]::UTF8)
    if ($lines.Count -eq 0 -or -not $lines[0]) { return $false }
    $p = $lines[0] -split "`t", 3
    if (-not $p[0]) { return $false }
    $script:TARGET = $p[0]
    if (-not $script:OUTLINES -and $p.Count -ge 2 -and $p[1]) { $script:OUTLINES = $p[1] }
    if (-not $script:CLASSES -and $p.Count -ge 3 -and $p[2]) { $script:CLASSES = $p[2] }
    return $true
  } catch { return $false }
}

function Get-SshConfigFiles {
  $cfgCandidates = New-Object System.Collections.Generic.List[string]
  if ($env:PEEK_SSH_CONFIG) {
    $cfgCandidates.Add($env:PEEK_SSH_CONFIG)
  } else {
    if ($env:USERPROFILE) { $cfgCandidates.Add((Join-Path $env:USERPROFILE '.ssh\config')) }
    if ($HOME) { $cfgCandidates.Add((Join-Path $HOME '.ssh\config')) }
    if ($env:APPDATA) {
      $vsSettings = Join-Path $env:APPDATA 'Code\User\settings.json'
      if (Test-Path -LiteralPath $vsSettings) {
        try {
          $rawVs = [IO.File]::ReadAllText($vsSettings, [Text.Encoding]::UTF8)
          if ($rawVs -match '"remote\.SSH\.configFile"\s*:\s*"([^"]+)"') {
            $vsCfg = $Matches[1] -replace '\\\\', '\'
            if ($vsCfg) { $cfgCandidates.Add($vsCfg) }
          }
        } catch {}
      }
    }
    if ($env:ProgramData) { $cfgCandidates.Add((Join-Path $env:ProgramData 'ssh\ssh_config')) }
  }

  $files = New-Object System.Collections.Generic.List[string]
  $seenFiles = @{}
  # Resolve nested Include directives once per file, even in a cycle.
  for ($i = 0; $i -lt $cfgCandidates.Count; $i++) {
    $cand = $cfgCandidates[$i]
    if (-not $cand -or -not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
    $realC = (Resolve-Path -LiteralPath $cand).ProviderPath
    if ($seenFiles.ContainsKey($realC.ToLowerInvariant())) { continue }
    $seenFiles[$realC.ToLowerInvariant()] = $true
    $files.Add($realC)
    $sshDir = Split-Path -Parent $realC
    foreach ($raw in [IO.File]::ReadAllLines($realC)) {
      $l = ($raw.Trim([char]0xFEFF) -replace '\s*#.*$', '').Trim()
      if ($l -match '^Include(?:\s*=\s*|\s+)(.+)$') {
        foreach ($tok in [regex]::Matches($Matches[1], '"[^"]+"|[^"\s]+')) {
          $t = $tok.Value.Trim('"')
          if (-not $t) { continue }
          $baseHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
          $pat = if ($t.StartsWith('~/') -or $t.StartsWith('~\')) { Join-Path $baseHome $t.Substring(2) }
                 elseif ([IO.Path]::IsPathRooted($t)) { $t } else { Join-Path $sshDir $t }
          foreach ($incFile in @(Get-ChildItem -Path $pat -File -ErrorAction SilentlyContinue)) {
            $rf = $incFile.FullName
            if (-not $seenFiles.ContainsKey($rf.ToLowerInvariant())) { $cfgCandidates.Add($rf) }
          }
        }
      }
    }
  }

  return $files.ToArray()
}

function Get-SshHosts {
  $gitSkip = @{ 'github.com' = 1; 'ssh.github.com' = 1; 'gitlab.com' = 1; 'bitbucket.org' = 1; 'gitee.com' = 1; 'vs-ssh.visualstudio.com' = 1 }
  $files = @(Get-SshConfigFiles)
  $out = New-Object System.Collections.Generic.List[object]
  $seen = @{}
  $knownIps = @{}

  foreach ($f in $files) {
    $curAliases = @(); $hn = ''; $usr = ''
    $allLines = @([IO.File]::ReadAllLines($f)) + @('Host __PEEK_EOF__')
    foreach ($raw in $allLines) {
      $l = ($raw.Trim([char]0xFEFF) -replace '\s*#.*$', '').Trim()
      if (-not $l) { continue }
      if ($l -notmatch '^([A-Za-z0-9_-]+)(?:\s*=\s*|\s+)(.+)$') { continue }
      $k = $Matches[1].ToLowerInvariant(); $v = $Matches[2].Trim().Trim('"')
      if ($k -eq 'host') {
        if ($curAliases.Count -gt 0) {
          $det = if ($usr -and $hn) { "$usr@$hn" } elseif ($hn) { $hn } else { $usr }
          if ($hn) { $knownIps[$hn.ToLowerInvariant()] = $true }
          if ($usr -and $hn) { $seen["$($usr.ToLowerInvariant())@$($hn.ToLowerInvariant())"] = $true }
          foreach ($a in $curAliases) {
            $al = $a.ToLowerInvariant()
            if (-not $gitSkip.ContainsKey($al) -and (-not $hn -or -not $gitSkip.ContainsKey($hn.ToLowerInvariant())) -and -not $seen.ContainsKey($al)) {
              $seen[$al] = $true
              $out.Add([PSCustomObject]@{ Alias = $a; Detail = $det; Source = 'config' })
            }
          }
        }
        if ($v -eq '__PEEK_EOF__') { break }
        $curAliases = @($v -split '\s+' | ForEach-Object { $_.Trim('"') } | Where-Object { $_ -and $_ -notmatch '[*?!]' })
        $hn = ''; $usr = ''
      } elseif ($k -eq 'hostname') { $hn = $v }
      elseif ($k -eq 'user') { $usr = $v }
    }
  }

  if (-not $env:PEEK_SSH_CONFIG) {
    # Also discover user@host targets from PowerShell command history
    $histPaths = @()
    if ($env:APPDATA) {
      $histPaths += (Join-Path $env:APPDATA 'Microsoft\Windows\PowerShell\PSReadLine\ConsoleHost_history.txt')
    }
    foreach ($hp in $histPaths) {
      if (-not (Test-Path -LiteralPath $hp -PathType Leaf)) { continue }
      try {
        $hlines = [IO.File]::ReadAllLines($hp)
        for ($idx = $hlines.Count - 1; $idx -ge 0 -and $idx -ge ($hlines.Count - 500); $idx--) {
          $hl = $hlines[$idx].Trim()
          if ($hl -match '^(?:ssh|peek)\s+(?:-[^\s]+\s+)*([A-Za-z0-9._-]+@[A-Za-z0-9._-]+)(?:[:\s]|$)') {
            $uh = $Matches[1]; $hostPart = ($uh -split '@', 2)[1].ToLowerInvariant()
            if (-not $gitSkip.ContainsKey($hostPart) -and -not $seen.ContainsKey($uh.ToLowerInvariant())) {
              $seen[$uh.ToLowerInvariant()] = $true
              $knownIps[$hostPart] = $true
              $out.Add([PSCustomObject]@{ Alias = $uh; Detail = 'recent ssh'; Source = 'history' })
            }
          }
        }
      } catch {}
    }

    # Also discover plaintext hosts from known_hosts (when not hashed and not already listed)
    $khList = @()
    if ($env:USERPROFILE) { $khList += (Join-Path $env:USERPROFILE '.ssh\known_hosts') }
    if ($HOME) { $khList += (Join-Path $HOME '.ssh\known_hosts') }
    foreach ($kh in $khList) {
      if (-not (Test-Path -LiteralPath $kh -PathType Leaf)) { continue }
      try {
        foreach ($kl in [IO.File]::ReadAllLines($kh)) {
          $kl = $kl.Trim([char]0xFEFF).Trim()
          if (-not $kl -or $kl.StartsWith('#') -or $kl.StartsWith('|') -or $kl.StartsWith('@')) { continue }
          $firstField = ($kl -split '\s+', 2)[0]
          foreach ($tok in ($firstField -split ',')) {
            $h = $tok
            if ($h -match '^\[([^\]]+)\]:(\d+)$') { $h = $Matches[1] }
            $hl = $h.ToLowerInvariant()
            if ($h -and $h -notmatch '[*?]' -and -not $gitSkip.ContainsKey($hl) -and -not $knownIps.ContainsKey($hl) -and -not $seen.ContainsKey($hl)) {
              $seen[$hl] = $true
              $out.Add([PSCustomObject]@{ Alias = $h; Detail = 'known_hosts'; Source = 'known_hosts' })
            }
          }
        }
      } catch {}
    }
  }
  return $out.ToArray()
}

function Test-KnownSshHost([string]$name) {
  if ($name -match '@') { return $true }
  foreach ($h in @(Get-SshHosts)) { if ($h.Alias -eq $name) { return $true } }
  return $false
}

function Invoke-UiPick([string]$prompt, [string]$header, [string]$expect, [object[]]$items) {
  # $items: array of @{ Id = '...'; FzfLabel = '...'; MenuLabel = '...' }
  $items = @($items | Where-Object { $_ -ne $null })
  if ($items.Count -eq 0) { return $null }
  $fzf = $null
  if (-not $env:PEEK_NO_FZF) {
    $c = Get-Command fzf -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { $fzf = $c.Source }
  }
  if ($fzf) {
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($it in $items) { $lines.Add("$($it.Id)`t$($it.FzfLabel)") }
    $fArgs = @('--height=60%', '--layout=reverse', '--border', "--delimiter=`t", '--with-nth=2..', "--prompt=$prompt", "--header=$header")
    if ($expect) { $fArgs += "--expect=$expect" }
    $res = @($lines | & $fzf @fArgs)
    if ($LASTEXITCODE -ne 0 -or $res.Count -eq 0) { return $null }
    if ($expect) {
      if ($res.Count -lt 2) { return $null }
      return [PSCustomObject]@{ Key = $res[0]; Id = ($res[1] -split "`t", 2)[0] }
    }
    return [PSCustomObject]@{ Key = ''; Id = ($res[0] -split "`t", 2)[0] }
  }
  Say ''
  Say "  $PINK${BOLD}$($prompt.TrimEnd(' ', '>'))$N"
  if ($header) { Dim "  $header" }
  for ($k = 0; $k -lt $items.Count; $k++) {
    Say "  $PINK[$($k + 1)]$N $($items[$k].MenuLabel)"
  }
  while ($true) {
    $ch = (Read-Host '  Select [1] (q to cancel)').Trim()
    if (-not $ch) { $ch = '1' }
    if ($ch -match '^[qQ]$') { return $null }
    if ($expect -and $ch -match '^([ped])(\d+)$') {
      $pfx = $Matches[1]; $num = [int]$Matches[2]
      if ($num -ge 1 -and $num -le $items.Count) {
        $kmap = @{ 'p' = 'ctrl-p'; 'e' = 'ctrl-e'; 'd' = 'ctrl-d' }
        return [PSCustomObject]@{ Key = $kmap[$pfx]; Id = $items[$num - 1].Id }
      }
    }
    $num = 0
    if ([int]::TryParse($ch, [ref]$num) -and $num -ge 1 -and $num -le $items.Count) {
      return [PSCustomObject]@{ Key = ''; Id = $items[$num - 1].Id }
    }
    Err "invalid selection: $ch"
  }
}

$IMG_RX = '\.(svs|ndpi|mrxs|scn|bif|vms|vmu|dcm|btf|tf2|tf8|tiff?|png|jpe?g|bmp|webp|gif)$'
$REMOTE_LS_BODY = 'case "$d" in "~") d=$HOME;; "~/"*) d="$HOME/${d#\~/}";; esac; if [ -n "$d" ] && [ "$d" != "." ]; then cd -- "$d" 2>/dev/null || cd "$HOME" 2>/dev/null || cd /; fi; p=$(pwd); printf "PWD\t%s\n" "$p"; ni=0; ng=0; for f in *; do [ -f "$f" ] || continue; case "$f" in *.geojson|*.GEOJSON|*.geo.json) ng=$((ng+1));; *.svs|*.SVS|*.ndpi|*.NDPI|*.mrxs|*.MRXS|*.scn|*.SCN|*.bif|*.BIF|*.vms|*.VMS|*.vmu|*.VMU|*.dcm|*.DCM|*.btf|*.BTF|*.tif|*.TIF|*.tiff|*.TIFF|*.png|*.PNG|*.jpg|*.JPG|*.jpeg|*.JPEG|*.bmp|*.BMP|*.webp|*.WEBP|*.gif|*.GIF) ni=$((ni+1));; esac; done; printf "CNT\t%d\t%d\n" "$ni" "$ng"; for s in */; do [ -d "$s" ] && printf "DIR\t%s\n" "${s%/}"; done; for r in /data /media /mnt /scratch /share; do [ -d "$r" ] && printf "JMP\t%s\n" "$r"; done; printf "END\n"'

function Select-FolderInteractive([string]$hostName, [string]$startDir, [string]$title, [bool]$allowMkdir, $remoteProc) {
  $cur = if ($startDir) { $startDir } else { '.' }
  while ($true) {
    $pwdNow = ''; $nImg = 0; $nGeo = 0
    $dirs = New-Object System.Collections.Generic.List[string]
    $jumps = New-Object System.Collections.Generic.List[string]
    $parent = ''
    if ($hostName) {
      $shCmd = '(d=' + (Q $cur) + '; ' + $REMOTE_LS_BODY + ')'
      try {
        $cmdBytes = [Text.Encoding]::UTF8.GetBytes($shCmd + "`n")
        $remoteProc.StandardInput.BaseStream.Write($cmdBytes, 0, $cmdBytes.Length)
        $remoteProc.StandardInput.BaseStream.Flush()
        while ($true) {
          $ln = $remoteProc.StandardOutput.ReadLine()
          if ($null -eq $ln -or $ln -eq 'END') { break }
          $parts = $ln -split "`t", 3
          switch ($parts[0]) {
            'PWD' { if ($parts.Count -ge 2) { $pwdNow = $parts[1] } }
            'CNT' { if ($parts.Count -ge 3) { [void][int]::TryParse($parts[1], [ref]$nImg); [void][int]::TryParse($parts[2], [ref]$nGeo) } }
            'DIR' { if ($parts.Count -ge 2 -and $parts[1]) { $dirs.Add($parts[1]) } }
            'JMP' { if ($parts.Count -ge 2 -and $parts[1]) { $jumps.Add($parts[1]) } }
          }
        }
      } catch {}
      if (-not $pwdNow) {
        Err "could not read folders on $hostName"
        try {
          [void]$remoteProc.WaitForExit(500)
          if ($remoteProc.HasExited) {
            $errTxt = $remoteProc.StandardError.ReadToEnd()
            if ($errTxt) {
              foreach ($el in ($errTxt -split "`r?`n")) { if ($el.Trim()) { [Console]::Error.WriteLine("    $($el.Trim())") } }
            }
          }
        } catch {}
        return ''
      }
      if ($pwdNow -ne '/') {
        $ix = $pwdNow.TrimEnd('/').LastIndexOf('/')
        $parent = if ($ix -le 0) { '/' } else { $pwdNow.Substring(0, $ix) }
      }
    } else {
      $rp = $null
      try { $rp = (Resolve-Path -LiteralPath $cur -ErrorAction Stop).ProviderPath } catch {
        try { $rp = (Resolve-Path -LiteralPath $HOME -ErrorAction Stop).ProviderPath } catch { return '' }
      }
      $pwdNow = $rp
      $parent = Split-Path -Parent $pwdNow
      foreach ($fi in @(Get-ChildItem -LiteralPath $pwdNow -File -ErrorAction SilentlyContinue)) {
        if ($fi.Name -match '\.(geo)?json$') { $nGeo++ } elseif ($fi.Name -match $IMG_RX) { $nImg++ }
      }
      foreach ($di in @(Get-ChildItem -LiteralPath $pwdNow -Directory -ErrorAction SilentlyContinue)) {
        if (-not $di.Name.StartsWith('.')) { $dirs.Add($di.Name) }
      }
      try {
        foreach ($drv in @([IO.DriveInfo]::GetDrives())) {
          if ($drv.IsReady -and $pwdNow -ne $drv.Name) {
            $jumps.Add($drv.Name)
          }
        }
      } catch {}
    }

    $meta = @()
    if ($nImg -gt 0) { $meta += "$nImg images" }
    if ($nGeo -gt 0) { $meta += "$nGeo GeoJSON" }
    $metaStr = if ($meta.Count -gt 0) { "  ($($meta -join ', '))" } else { '' }

    $items = New-Object System.Collections.Generic.List[object]
    $items.Add(@{ Id = 'USE'; FzfLabel = "+ [Select this folder]: $pwdNow$metaStr"; MenuLabel = "$PINK${BOLD}+ [Select this folder]: $pwdNow$N$MUTE$metaStr$N" })
    if ($allowMkdir) {
      $items.Add(@{ Id = 'MKDIR'; FzfLabel = '+ Create a new subfolder here ...'; MenuLabel = "${PINK}+ Create a new subfolder here ...$N" })
    }
    if ($parent) {
      $items.Add(@{ Id = "GO:$parent"; FzfLabel = ".. (Up to $parent)"; MenuLabel = "$MUTE.. (Up to $parent)$N" })
    }
    foreach ($d in $dirs) {
      $sub = if ($hostName) { if ($pwdNow -eq '/') { "/$d" } else { "$($pwdNow.TrimEnd('/'))/$d" } } else { Join-Path $pwdNow $d }
      $items.Add(@{ Id = "GO:$sub"; FzfLabel = "[dir] $d/"; MenuLabel = "$BLUE[dir] $d/$N" })
    }
    foreach ($j in $jumps) {
      if ($hostName -and $pwdNow -ceq $j) { continue }
      $items.Add(@{ Id = "GO:$j"; FzfLabel = "-> Jump to $j"; MenuLabel = "$MUTE-> Jump to $j$N" })
    }
    $items.Add(@{ Id = 'MANUAL'; FzfLabel = 'Type or paste a path ...'; MenuLabel = "${MUTE}Type or paste a path ...$N" })

    $whereLbl = if ($hostName) { "${hostName}:$pwdNow" } else { $pwdNow }
    $pick = Invoke-UiPick "$title ($whereLbl) > " 'Enter: open subfolder or confirm [Select this folder] | Esc: cancel' '' $items.ToArray()
    if (-not $pick) { return '' }
    if ($pick.Id -eq 'USE') { return $pwdNow }
    if ($pick.Id -eq 'MKDIR') {
      $nm = (Read-Host "  New folder name inside $pwdNow").Trim().Trim('/', '\')
      if (-not $nm) { continue }
      return $(if ($hostName) { if ($pwdNow -eq '/') { "/$nm" } else { "$($pwdNow.TrimEnd('/'))/$nm" } } else { Join-Path $pwdNow $nm })
    }
    if ($pick.Id -eq 'MANUAL') {
      $mp = (Read-Host "  Path [$pwdNow]").Trim()
      return $(if ($mp) { $mp } else { $pwdNow })
    }
    if ($pick.Id.StartsWith('GO:')) { $cur = $pick.Id.Substring(3) }
  }
}

function Prompt-ManualSession([string]$defT = '', [string]$defA = '', [string]$defC = '') {
  if (-not $defA) { $defA = $script:OUTLINES }
  if (-not $defC) { $defC = $script:CLASSES }
  Say ''
  Say "  $PINK${BOLD}Workspace setup$N"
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

function Resolve-PickedHost([string]$hName, $hosts) {
  if (-not $hName -or $hName -match '@') { return $hName }
  $entry = $hosts | Where-Object { $_.Alias -eq $hName } | Select-Object -First 1
  if ($entry -and $entry.Source -eq 'known_hosts') {
    $defU = if ($env:USERNAME) { $env:USERNAME } else { '' }
    $u = (Read-Host "  SSH username on $hName$(if ($defU) { " [$defU]" } else { '' })").Trim()
    if (-not $u) { $u = $defU }
    if ($u) { return "$u@$hName" }
  }
  return $hName
}

$PRE_SSH = $null
$PRE_PORT = 0
$PRE_HOST = ''
$REMOTE_LOOP = 'exec sh -c ''while IFS= read -r PEEK_CMD; do eval "$PEEK_CMD"; done'''

function Invoke-WorkspaceWizard([string]$preHost = '') {
  $allHosts = @(Get-SshHosts)
  $hostName = $preHost
  if (-not $hostName) {
    $mitems = New-Object System.Collections.Generic.List[object]
    foreach ($h in $allHosts) {
      $det = if ($h.Detail) { "  ($($h.Detail))" } else { '' }
      $mitems.Add(@{ Id = "HOST:$($h.Alias)"; FzfLabel = "[server] $($h.Alias)$det"; MenuLabel = "$BLUE${BOLD}[server] $($h.Alias)$N$MUTE$det$N" })
    }
    $pwdStr = (Get-Location).ProviderPath
    $mitems.Add(@{ Id = 'LOCAL'; FzfLabel = "[local] This computer  ($pwdStr)"; MenuLabel = "$BLUE${BOLD}[local] This computer$N  $MUTE($pwdStr)$N" })
    $mitems.Add(@{ Id = 'ADDHOST'; FzfLabel = '+ Connect to another user@host ...'; MenuLabel = "${PINK}+ Connect to another user@host ...$N" })
    $mitems.Add(@{ Id = 'MANUAL'; FzfLabel = 'Type server:/path manually ...'; MenuLabel = "${MUTE}Type server:/path manually ...$N" })
    $pick = Invoke-UiPick 'Where are the slides? > ' 'Choose an SSH server or this computer' '' $mitems.ToArray()
    if (-not $pick) { exit 0 }
    if ($pick.Id.StartsWith('HOST:')) { $hostName = Resolve-PickedHost ($pick.Id.Substring(5)) $allHosts }
    elseif ($pick.Id -eq 'LOCAL') { $hostName = '' }
    elseif ($pick.Id -eq 'ADDHOST') {
      $hostName = (Read-Host '  SSH server (alias or user@host)').Trim()
      if (-not $hostName) { Err 'no server given'; exit 1 }
    } else { Prompt-ManualSession; return }
  } elseif ($hostName -eq '__LOCAL__') {
    $hostName = ''
  } else {
    $hostName = Resolve-PickedHost $hostName $allHosts
  }

  $remoteProc = $null
  $keepSsh = $false
  try {
    if ($hostName) {
      Need-Ssh
      $script:PRE_PORT = Free-Port
      Dim "connecting to $hostName ..."
      $endpoint = Resolve-SshEndpoint $hostName
      $sshArgs = @('-T', '-o', 'ServerAliveInterval=30', '-o', 'LogLevel=ERROR',
                   '-L', "$($script:PRE_PORT):127.0.0.1:$($script:PRE_PORT)") + $endpoint.argv + $REMOTE_LOOP
      $remoteProc = New-Proc $SSH $sshArgs $true
    }
    $startD = if ($hostName) { '.' } else { (Get-Location).ProviderPath }
    $slidesDir = Select-FolderInteractive $hostName $startD '1/2 Select SLIDES folder' $false $remoteProc
    if (-not $slidesDir) { exit 0 }
    $script:TARGET = if ($hostName) { "${hostName}:$slidesDir" } else { $slidesDir }

    if (-not $script:OUTLINES) {
      if ($hostName) {
        $ix = $slidesDir.TrimEnd('/').LastIndexOf('/')
        $parBase = if ($ix -le 0) { '' } else { $slidesDir.Substring(0, $ix) }
        $parAnn = "$parBase/annotations"
        $subAnn = "$($slidesDir.TrimEnd('/'))/annotations"
        $parStart = if ($parBase) { $parBase } else { '/' }
      } else {
        $parBase = Split-Path -Parent $slidesDir
        if (-not $parBase) { $parBase = $slidesDir }
        $parAnn = Join-Path $parBase 'annotations'
        $subAnn = Join-Path $slidesDir 'annotations'
        $parStart = $parBase
      }
      $aitems = @(
        @{ Id = "ANN:$parAnn"; FzfLabel = "* $parAnn  (recommended sibling folder)"; MenuLabel = "$PINK${BOLD}* $parAnn$N  $MUTE(recommended sibling folder)$N" },
        @{ Id = "ANN:$subAnn"; FzfLabel = "* $subAnn"; MenuLabel = "$BLUE* $subAnn$N" },
        @{ Id = 'BROWSE'; FzfLabel = 'Browse or create another folder ...'; MenuLabel = "${BLUE}Browse or create another folder ...$N" },
        @{ Id = 'NONE'; FzfLabel = '- Skip (view only, or choose later in browser)'; MenuLabel = "$MUTE- Skip (view only, or choose later in browser)$N" }
      )
      $apick = Invoke-UiPick '2/2 Save ANNOTATIONS in > ' 'Pure <slide>.geojson files auto-save here (backups in .peek/)' '' $aitems
      if ($apick) {
        if ($apick.Id.StartsWith('ANN:')) { $script:OUTLINES = $apick.Id.Substring(4) }
        elseif ($apick.Id -eq 'BROWSE') {
          $chosenAnn = Select-FolderInteractive $hostName $parStart '2/2 Select ANNOTATIONS folder' $true $remoteProc
          if ($chosenAnn) { $script:OUTLINES = $chosenAnn }
        } elseif ($apick.Id -eq 'NONE') { $script:OUTLINES = '' }
      }
    }
    if ($remoteProc -and -not $remoteProc.HasExited) {
      $script:PRE_SSH = $remoteProc
      $script:PRE_HOST = $hostName
      $keepSsh = $true
    }
  } finally {
    if ($remoteProc -and -not $keepSsh) {
      try { $remoteProc.StandardInput.Close() } catch {}
      try { if (-not $remoteProc.HasExited) { $remoteProc.Kill() } } catch {}
    }
  }
}

function Apply-SessionRow($r) {
  $script:TARGET = $r.Target
  if (-not $script:OUTLINES -and $r.Ann) { $script:OUTLINES = $r.Ann }
  if (-not $script:CLASSES -and $r.Classes) { $script:CLASSES = $r.Classes }
}

function Pick-Session {
  while ($true) {
    $rows = @(Read-Sessions)
    $hosts = @(Get-SshHosts)
    if ($rows.Count -eq 0) { Invoke-WorkspaceWizard; return }
    $pinT = ''; $pinA = ''
    if (Test-Path -LiteralPath $PINNED_FILE) {
      try {
        $pl = [IO.File]::ReadAllLines($PINNED_FILE, [Text.Encoding]::UTF8)
        if ($pl.Count -gt 0 -and $pl[0]) { $pp = $pl[0] -split "`t", 3; $pinT = $pp[0]; if ($pp.Count -ge 2) { $pinA = $pp[1] } }
      } catch {}
    }
    $items = New-Object System.Collections.Generic.List[object]
    for ($k = 0; $k -lt $rows.Count; $k++) {
      $r = $rows[$k]; $age = Rel-Age $r.Ts
      $isPin = ($r.Target -eq $pinT -and $r.Ann -eq $pinA)
      $fzb = $(if ($isPin) { ' [PINNED]' } else { '' }) + $(if ($r.Ann) { "  [ann: $($r.Ann)]" } else { '' }) + $(if ($r.Classes) { "  [$($r.Classes)]" } else { '' })
      $mnb = $(if ($isPin) { " ${PINK}[PINNED]$N" } else { '' }) + $(if ($r.Ann) { "  ${PINK}[ann: $($r.Ann)]$N" } else { '' }) + $(if ($r.Classes) { "  $MUTE[$($r.Classes)]$N" } else { '' })
      $items.Add(@{
        Id        = "$k"
        FzfLabel  = "[recent] $($r.Target)$fzb  ($age)"
        MenuLabel = "$BLUE$($r.Target)$N$mnb  $MUTE($age)$N"
      })
    }
    foreach ($h in $hosts) {
      $det = if ($h.Detail) { " ($($h.Detail))" } else { '' }
      $items.Add(@{
        Id        = "HOST:$($h.Alias)"
        FzfLabel  = "[server] $($h.Alias)$det  -> browse folders ..."
        MenuLabel = "${PINK}[server] $($h.Alias)$N$MUTE$det -> browse folders ...$N"
      })
    }
    $items.Add(@{ Id = 'browse_loc'; FzfLabel = '[local] This computer -> browse folders ...'; MenuLabel = "${BLUE}[local] This computer -> browse folders ...$N" })
    $items.Add(@{ Id = 'add_host'; FzfLabel = '+ Connect to another user@host ...'; MenuLabel = "${PINK}+ Connect to another user@host ...$N" })
    $items.Add(@{ Id = 'manual'; FzfLabel = 'Type server:/path manually ...'; MenuLabel = "${MUTE}Type server:/path manually ...$N" })

    $hdr = 'Enter: open | p1 / Ctrl-P: pin default | e1 / Ctrl-E: edit | d1 / Ctrl-D: remove'
    $pick = Invoke-UiPick "peek $VERSION > " $hdr 'ctrl-e,ctrl-d,ctrl-p' $items.ToArray()
    if (-not $pick) { exit 0 }
    if ($pick.Id.StartsWith('HOST:')) { Invoke-WorkspaceWizard ($pick.Id.Substring(5)); return }
    if ($pick.Id -eq 'browse_loc') { Invoke-WorkspaceWizard '__LOCAL__'; return }
    if ($pick.Id -eq 'add_host') {
      $nh = (Read-Host '  SSH server (alias or user@host)').Trim()
      if (-not $nh) { continue }
      Invoke-WorkspaceWizard $nh; return
    }
    if ($pick.Id -eq 'manual') { Prompt-ManualSession; return }
    $idx = 0
    if ([int]::TryParse($pick.Id, [ref]$idx) -and $idx -ge 0 -and $idx -lt $rows.Count) {
      if ($pick.Key -eq 'ctrl-d') {
        $keep = @(); for ($k = 0; $k -lt $rows.Count; $k++) { if ($k -ne $idx) { $keep += $rows[$k] } }
        Write-Sessions $keep; continue
      }
      if ($pick.Key -eq 'ctrl-e') { $r = $rows[$idx]; Prompt-ManualSession $r.Target $r.Ann $r.Classes; return }
      if ($pick.Key -eq 'ctrl-p') { $script:PIN = $true; Apply-SessionRow $rows[$idx]; return }
      Apply-SessionRow $rows[$idx]; return
    }
  }
}

# --- arguments ---------------------------------------------------------------------------
$PYTHON = "$env:PEEK_PYTHON"; $OPEN = $true; $SETUP = $false; $LAST = $false; $RECENT = $false
$PIN = $false; $UNPIN = $false; $APP_MODE = $false; $HUB_DAEMON = $false; $CLI_MODE = [bool]$env:PEEK_CLI
$SHARE_MODE = ''; $SHARE_ID = ''; $SHARE_PORT = 0
$TARGET = ''; $SETUP_HOST = ''
$OVERLAYS = @()
$OUTLINES = ''; $CLASSES = ''
$argv = @($args)
for ($i = 0; $i -lt $argv.Count; $i++) {
  $a = [string]$argv[$i]
  switch -regex ($a) {
    '^(-h|--help|/\?)$' { Usage; exit 0 }
    '^(-V|--version)$'  { Say "peek $VERSION"; exit 0 }
    '^--desktop$'       { $DESKTOP = $true; break }
    '^--app$'           { $APP_MODE = $true; break }
    '^--hub-daemon$'    { $HUB_DAEMON = $true; $NO_WIN = $true; break }
    '^--cli$'           { $CLI_MODE = $true; break }
    '^--pin$'           { $PIN = $true; break }
    '^--unpin$'         { $UNPIN = $true; break }
    '^--share$'         { $SHARE_MODE = 'start'; break }
    '^--shares$'        { $SHARE_MODE = 'list'
                          if ($i + 1 -lt $argv.Count -and -not ([string]$argv[$i + 1]).StartsWith('-')) { $i++; $TARGET = [string]$argv[$i] }
                          break }
    '^--unshare$'       { $SHARE_MODE = 'stop'
                          if ($i + 1 -lt $argv.Count -and -not ([string]$argv[$i + 1]).StartsWith('-')) { $i++; $SHARE_ID = [string]$argv[$i] }
                          break }
    '^--port$'          { $i++
                          if ($i -ge $argv.Count -or [string]$argv[$i] -notmatch '\A[0-9]{1,5}\z' -or [int]$argv[$i] -gt 65535) {
                            Err 'Use --port 1-65535 or 0 for automatic.'; exit 1
                          }
                          $SHARE_PORT = [int]$argv[$i]; break }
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

# The recent-folder shortcut grants write access only through an explicit -a.
if ($SHARE_MODE -ne 'start' -or -not $LAST) {
  if (-not $OUTLINES) {
    $OUTLINES = if ($env:PEEK_ANNOTATIONS) { "$env:PEEK_ANNOTATIONS" } else { "$env:PEEK_OUTLINES" }
  }
  if (-not $CLASSES) { $CLASSES = "$env:PEEK_CLASSES" }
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
$SHARE_BOOT = 'import sys,os,base64,subprocess as sp;j=sys.stdin.readline().strip();b=sys.stdin.readline().strip();d=os.environ.get("PEEK_CONFIG_DIR") or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),"peek");os.makedirs(d,mode=0o700,exist_ok=True);p=os.path.join(d,"peek_share_server.py");t=p+"."+str(os.getpid())+".tmp";fd=os.open(t,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600);os.write(fd,base64.b64decode(b));os.close(fd);os.replace(t,p);sys.exit(sp.call([sys.executable,"-u",p,"--share-ctl",sys.argv[1],"--share-json",j]))'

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

function New-Proc([string]$exe, [string[]]$argList, [bool]$capture, [hashtable]$extraEnv = $null) {
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $exe
  $psi.Arguments = (@($argList) | ForEach-Object { WinArg $_ }) -join ' '
  $psi.UseShellExecute = $false
  if ($script:NO_WIN) { $psi.CreateNoWindow = $true }
  $psi.RedirectStandardInput = $true
  if ($capture) {
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8; $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  }
  if ($extraEnv) {
    foreach ($ek in $extraEnv.Keys) { $psi.EnvironmentVariables[[string]$ek] = [string]$extraEnv[$ek] }
  }
  try { [Diagnostics.Process]::Start($psi) }
  finally {
    # The hub retains Process.StartInfo for as long as the viewer is open.
    if ($extraEnv) { $psi.EnvironmentVariables.Remove('PEEK_SSH_PASS') }
  }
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

# Keep the port in the workspace key, distinct from the local forwarding port.
# Every SSH launch (including CLI --last) must first turn that key back into argv.
function Resolve-SshEndpoint([string]$h, [string]$usr = '', [string]$portStr = '') {
  if ($h -notmatch '\A(?:([\w.][\w.$+-]*)@)?([\w.][\w.-]*)(?:#([0-9]{1,5}))?\z') { throw 'Invalid SSH address.' }
  $inlineUser = $Matches[1]; $addr = $Matches[2]; $inlinePort = $Matches[3]
  if ($inlineUser -and $usr -and $inlineUser -cne $usr) { throw 'Conflicting SSH usernames.' }
  if (-not $usr) { $usr = $inlineUser }
  if ($usr -and $usr -notmatch '\A[\w.][\w.$+-]*\z') { throw 'Invalid SSH username.' }
  if ($inlinePort -and $portStr -and $inlinePort -ne $portStr) { throw 'Conflicting SSH ports.' }
  if (-not $portStr) { $portStr = $inlinePort }
  $dest = if ($usr) { "$usr@$addr" } else { $addr }
  $key = $dest
  $sshArgs = @()
  if ($env:PEEK_SSH_CONFIG -and (Test-Path -LiteralPath $env:PEEK_SSH_CONFIG -PathType Leaf)) {
    $sshArgs += @('-F', $env:PEEK_SSH_CONFIG)
  }
  if ($portStr) {
    if ($portStr -notmatch '\A[0-9]{1,5}\z' -or [int]$portStr -lt 1 -or [int]$portStr -gt 65535) { throw 'Invalid SSH port.' }
    $portStr = [string][int]$portStr
    $key += "#$portStr"
    $sshArgs += @('-p', $portStr)
  }
  $sshArgs += $dest
  return @{ user = $usr; address = $addr; port = $portStr; key = $key; argv = $sshArgs }
}

function Run-Remote([string]$h, [string]$cmd) {   # run a shell command on a server, output shown here
  $endpoint = Resolve-SshEndpoint $h
  $p = New-Proc $SSH (@('-T', '-o', 'ClearAllForwardings=yes') + $endpoint.argv + $REMOTE) $false
  $b = [Text.Encoding]::UTF8.GetBytes($cmd + "`n")
  $p.StandardInput.BaseStream.Write($b, 0, $b.Length); $p.StandardInput.Close()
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

function Open-AppWindow([string]$u) {
  if (-not $OPEN) { return }
  try {
    if ($IsMacOS) { & open $u; return }
    if ($IsLinux) { & xdg-open $u *> $null; return }
    $cands = @()
    foreach ($pf in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, $env:LOCALAPPDATA)) {
      if ($pf) { $cands += (Join-Path $pf 'Microsoft\Edge\Application\msedge.exe') }
    }
    foreach ($pf in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
      if ($pf) { $cands += (Join-Path $pf 'Google\Chrome\Application\chrome.exe') }
    }
    foreach ($b in $cands) {
      if ($b -and (Test-Path -LiteralPath $b -PathType Leaf)) {
        try {
          Start-Process -FilePath $b -ArgumentList @("--app=$u") -ErrorAction Stop | Out-Null
          return
        } catch { continue }
      }
    }
    Start-Process $u -ErrorAction Stop | Out-Null
  } catch {
    if ($APP_MODE -or -not $TARGET) { throw "Cannot open the browser. $_" }
    Err "Cannot open a browser. Open the printed URL manually."
  }
}

$HUB_LS_MK = (
  'fail() { printf "ERR\t%s\nEND\n" "$1"; exit 0; }; unset CDPATH; ' +
  'case "$d" in "~") d=$HOME;; "~/"*) d="$HOME/${d#??}";; /*) ;; *) d="./$d";; esac; ' +
  '[ -e "$d" ] || fail ENOENT; [ -d "$d" ] || fail ENOTDIR; ' +
  'cd "$d" 2>/dev/null || fail EACCES; ' +
  'if [ -n "$mk" ]; then mkdir -p "./$mk" 2>/dev/null || fail EMKDIR; ' +
  'cd "./$mk" 2>/dev/null || fail EACCES; fi; ' +
  '[ -r . ] && [ -x . ] || fail EACCES; ' +
  'p=$(pwd -L) || fail EACCES; printf "PWD\t%s\n" "$p"; ni=0; ng=0; ' +
  'for f in *; do [ -f "$f" ] || continue; case "$f" in ' +
  '*.geojson|*.GEOJSON|*.geo.json) ng=$((ng+1));; ' +
  '*.svs|*.SVS|*.ndpi|*.NDPI|*.mrxs|*.MRXS|*.scn|*.SCN|*.bif|*.BIF|*.vms|*.VMS|*.vmu|*.VMU|*.dcm|*.DCM|' +
  '*.btf|*.BTF|*.tif|*.TIF|*.tiff|*.TIFF|*.png|*.PNG|*.jpg|*.JPG|*.jpeg|*.JPEG|*.bmp|*.BMP|*.webp|*.WEBP|*.gif|*.GIF) ni=$((ni+1));; ' +
  'esac; done; printf "CNT\t%d\t%d\n" "$ni" "$ng"; ' +
  'for s in */; do [ -d "$s" ] && printf "DIR\t%s\n" "${s%/}"; done; ' +
  'for r in /data /media /mnt /scratch /share; do [ -d "$r" ] && printf "JMP\t%s\n" "$r"; done; ' +
  'printf "END\n"'
)

function Get-AskpassCmd {
  # Never run a pre-existing helper. Create the directory with a private ACL
  # from the start, even if the parent normally grants other users access.
  $windows = [Environment]::OSVersion.Platform -eq 'Win32NT'
  $base = if ($windows) { $env:LOCALAPPDATA } else { $CONF_DIR }
  if (-not $base) { throw 'No private location available for SSH authentication.' }
  $dir = Join-Path $base ('peek-askpass-' + [Guid]::NewGuid().ToString('N'))
  if ($windows) {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $sid, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    if ($PSVersionTable.PSEdition -eq 'Desktop') {
      [void][IO.Directory]::CreateDirectory($dir, $acl)
    } else {
      [IO.FileSystemAclExtensions]::Create([IO.DirectoryInfo]::new($dir), $acl)
    }
    # Neither cmd.exe nor PowerShell evaluates the password as part of a command.
    $body = '@echo off' + "`r`n" + '"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -WindowStyle Hidden -Command "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); [Console]::Out.WriteLine($env:PEEK_SSH_PASS)"' + "`r`n"
    $p = Join-Path $dir 'askpass.cmd'
  } else {
    [void][IO.Directory]::CreateDirectory($dir, [IO.UnixFileMode]::UserRead -bor [IO.UnixFileMode]::UserWrite -bor [IO.UnixFileMode]::UserExecute)
    $body = '#!/bin/sh' + "`n" + 'printf "%s\n" "$PEEK_SSH_PASS"' + "`n"
    $p = Join-Path $dir 'askpass'
  }
  try {
    [IO.File]::WriteAllText("$p.tmp", $body, [Text.Encoding]::ASCII)
    if (-not $windows) { [IO.File]::SetUnixFileMode("$p.tmp", [IO.File]::GetUnixFileMode($dir)) }
    [IO.File]::Move("$p.tmp", $p)
    if ($windows -and $p -match '\s') {
      try {
        $sp = (New-Object -ComObject Scripting.FileSystemObject).GetFile($p).ShortPath
        if ($sp) { return $sp }
      } catch {}
    }
    return $p
  } catch {
    Remove-AskpassCmd $p
    throw
  }
}

function Remove-AskpassCmd([string]$p) {
  if (-not $p) { return }
  try {
    [IO.File]::Delete("$p.tmp")
    [IO.File]::Delete($p)
    [IO.Directory]::Delete([IO.Path]::GetDirectoryName($p))
  } catch {}
}

function Ensure-LocalPubKey {
  $baseHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
  $sshDir = Join-Path $baseHome '.ssh'
  if (-not (Test-Path -LiteralPath $sshDir)) { [void](New-Item -ItemType Directory -Path $sshDir -Force) }
  foreach ($nm in 'id_ed25519.pub', 'id_rsa.pub', 'id_ecdsa.pub') {
    $kp = Join-Path $sshDir $nm
    if (Test-Path -LiteralPath $kp -PathType Leaf) {
      try {
        $pub = ([IO.File]::ReadAllText($kp, [Text.Encoding]::UTF8)).Trim()
        if ($pub.StartsWith('ssh-') -or $pub.StartsWith('ecdsa-')) { return $pub }
      } catch {}
    }
  }
  $kg = Get-Command ssh-keygen -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $kg) { return '' }
  $kf = Join-Path $sshDir 'id_ed25519'
  try {
    $p = New-Proc $kg.Source @('-t', 'ed25519', '-N', '', '-f', $kf, '-q') $true
    $p.StandardInput.Close()
    [void]$p.WaitForExit(15000)
    if (Test-Path -LiteralPath "$kf.pub" -PathType Leaf) {
      return ([IO.File]::ReadAllText("$kf.pub", [Text.Encoding]::UTF8)).Trim()
    }
  } catch {}
  return ''
}

# ssh uses the first value assigned to each option. Appending an explicit
# alias after a matching wildcard cannot override its connection settings.
function Test-SshAliasConflict([string]$alias, $endpoint) {
  $expectedPort = if ($endpoint.port) { $endpoint.port } else { '22' }
  foreach ($file in @(Get-SshConfigFiles)) {
    $applies = $true
    foreach ($raw in [IO.File]::ReadAllLines($file)) {
      $line = ($raw -replace '\s*#.*$', '').Trim()
      if ($line -notmatch '^(Host|Match|HostName|User|Port)(?:\s*=\s*|\s+)(.+)$') { continue }
      $key = $Matches[1]; $value = $Matches[2].Trim()
      if ($key -eq 'Host') {
        $applies = $false; $literal = $false
        foreach ($token in ($value -split '\s+')) {
          $pattern = $token.Trim('"')
          $rx = '\A' + [regex]::Escape($pattern.TrimStart('!')).Replace('\*', '.*').Replace('\?', '.') + '\z'
          if ($alias -notmatch $rx) { continue }
          if ($pattern.StartsWith('!')) { $applies = $false; break }
          $applies = $true
          if ($alias -eq $pattern) { $literal = $true }
        }
        if ($applies -and $literal) { return $true }
      } elseif ($key -eq 'Match') {
        $applies = $value -eq 'all'
      } elseif ($applies) {
        $value = $value.Trim('"')
        if (($key -eq 'User' -and $value -cne $endpoint.user) -or
            ($key -eq 'HostName' -and $value -ne $endpoint.address) -or
            ($key -eq 'Port' -and $value -ne $expectedPort)) { return $true }
      }
    }
  }
  return $false
}

function Add-SshConfigEntry([string]$alias, $endpoint) {
  if (Test-SshAliasConflict $alias $endpoint) { return $false }
  $baseHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
  $sshDir = Join-Path $baseHome '.ssh'
  $cfg = if ($env:PEEK_SSH_CONFIG) { $env:PEEK_SSH_CONFIG } else { Join-Path $sshDir 'config' }
  [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($cfg)))
  $blk = "`r`nHost $alias`r`n  HostName $($endpoint.address)`r`n  User $($endpoint.user)`r`n"
  if ($endpoint.port) { $blk += "  Port $($endpoint.port)`r`n" }
  [IO.File]::AppendAllText($cfg, $blk, (New-Object Text.UTF8Encoding($false)))
  return $true
}

function Parse-Query([string]$qs) {
  $res = @{}
  if (-not $qs) { return $res }
  foreach ($part in ($qs.TrimStart('?') -split '&')) {
    if (-not $part) { continue }
    $kv = $part -split '=', 2
    $k = [Uri]::UnescapeDataString($kv[0].Replace('+', ' '))
    $v = if ($kv.Count -ge 2) { [Uri]::UnescapeDataString($kv[1].Replace('+', ' ')) } else { '' }
    $res[$k] = $v
  }
  return $res
}

function Hub-ValidPath([string]$pathStr, [string]$mkdirName) {
  # The remote transport is line-oriented. A new folder stays relative to the selected folder.
  return ($pathStr -notmatch '[\x00\r\n\t]' -and $mkdirName -notmatch '[\x00\r\n\t]|^[\\/]|^[a-z]:|(^|[\\/])\.{1,2}([\\/]|$)')
}

function Hub-LocalLs([string]$pathStr, [string]$mkdirName) {
  if (-not (Hub-ValidPath $pathStr $mkdirName)) { throw [ArgumentException]::new('Invalid folder path.') }
  $baseHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
  $cur = if ($pathStr) { $pathStr } else { $baseHome }
  if ($cur -eq '~') { $cur = $baseHome }
  elseif ($cur -match '^~[\\/]') { $cur = Join-Path $baseHome $cur.Substring(2) }
  $provider = $null; $drive = $null
  $cur = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($cur, [ref]$provider, [ref]$drive)
  if ($provider.Name -ne 'FileSystem') { throw [ArgumentException]::new('Invalid folder path.') }
  # Unlike Test-Path, GetAttributes preserves "access denied" vs "not found".
  if (-not ([IO.File]::GetAttributes($cur) -band [IO.FileAttributes]::Directory)) {
    throw "Not a folder: $cur"
  }
  if ($mkdirName) {
    $cur = [IO.Directory]::CreateDirectory([IO.Path]::Combine($cur, $mkdirName)).FullName
  }
  $parent = Split-Path -Parent $cur
  if (-not $parent -or $parent -eq $cur) { $parent = '' }
  $nImg = 0; $nGeo = 0
  $dirs = New-Object System.Collections.Generic.List[string]
  $jumps = New-Object System.Collections.Generic.List[string]
  foreach ($fi in @(Get-ChildItem -LiteralPath $cur -File -ErrorAction Stop)) {
    if ($fi.Name -match '\.(geo)?json$') { $nGeo++ } elseif ($fi.Name -match $IMG_RX) { $nImg++ }
  }
  foreach ($di in @(Get-ChildItem -LiteralPath $cur -Directory -ErrorAction Stop | Sort-Object Name)) {
    if (-not $di.Name.StartsWith('.')) { $dirs.Add($di.Name) }
  }
  if ($baseHome -and $baseHome -ne $cur) { $jumps.Add($baseHome) }
  try {
    foreach ($drv in @([IO.DriveInfo]::GetDrives())) {
      if ($drv.IsReady -and $cur -ne $drv.Name) {
        $jumps.Add($drv.Name)
      }
    }
  } catch {}
  return @{
    pwd    = [string]$cur
    parent = [string]$parent
    n_img  = [int]$nImg
    n_geo  = [int]$nGeo
    dirs   = [object[]]@($dirs.ToArray())
    jumps  = [object[]]@($jumps.ToArray())
  }
}

function Hub-LocalResult([string]$pathStr, [string]$mkdirName) {
  try {
    return @{ ok = $true; dir = (Hub-LocalLs $pathStr $mkdirName) }
  } catch {
    $cause = $_.Exception.GetBaseException()
    $code = if ($cause -is [UnauthorizedAccessException] -or $_.CategoryInfo.Category -eq 'PermissionDenied') { 'EACCES' }
            elseif ($cause -is [IO.FileNotFoundException] -or $cause -is [IO.DirectoryNotFoundException] -or $_.CategoryInfo.Category -eq 'ObjectNotFound') { 'ENOENT' }
            elseif ($cause.Message -like 'Not a folder:*') { 'ENOTDIR' }
            elseif ($mkdirName -and $cause -is [IO.IOException]) { 'EMKDIR' }
            else { 'EINVAL' }
    return @{ ok = $false; code = $code; error = $cause.Message }
  }
}

function Hub-RemoteLs($proc, [string]$curDir, [string]$mkdirName) {
  $dVal = if ($curDir) { $curDir } else { '.' }
  if (-not (Hub-ValidPath $dVal $mkdirName)) {
    return @{ ok = $false; code = 'EINVAL'; error = 'Invalid folder path.' }
  }
  $shCmd = '(d=' + (Q $dVal) + '; mk=' + (Q $mkdirName) + '; ' + $HUB_LS_MK + ')'
  $b = [Text.Encoding]::UTF8.GetBytes($shCmd + "`n")
  $proc.StandardInput.BaseStream.Write($b, 0, $b.Length)
  $proc.StandardInput.BaseStream.Flush()
  $pwdNow = ''; $nImg = 0; $nGeo = 0; $lsError = ''
  $dirs = New-Object System.Collections.Generic.List[string]
  $jumps = New-Object System.Collections.Generic.List[string]
  while ($true) {
    $ln = $proc.StandardOutput.ReadLine()
    if ($null -eq $ln) { return $null }
    if ($ln -eq 'END') { break }
    $parts = $ln -split "`t", 3
    switch ($parts[0]) {
      'ERR' { $lsError = $parts[1] } # Consume END as well, leaving the session ready for the next path.
      'PWD' { if ($parts.Count -ge 2) { $pwdNow = $parts[1] } }
      'CNT' { if ($parts.Count -ge 3) { [void][int]::TryParse($parts[1], [ref]$nImg); [void][int]::TryParse($parts[2], [ref]$nGeo) } }
      'DIR' { if ($parts.Count -ge 2 -and $parts[1] -and -not $parts[1].StartsWith('.')) { $dirs.Add($parts[1]) } }
      'JMP' { if ($parts.Count -ge 2 -and $parts[1]) { $jumps.Add($parts[1]) } }
    }
  }
  if ($lsError) {
    $msg = switch ($lsError) {
      'ENOENT'  { 'Folder not found' }
      'ENOTDIR' { 'Not a folder' }
      'EACCES'  { 'Permission denied' }
      'EMKDIR'  { 'Cannot create folder' }
      default   { 'Invalid folder path' }
    }
    $target = if ($mkdirName) { $dVal.TrimEnd('/') + '/' + $mkdirName } else { $dVal }
    return @{ ok = $false; code = $lsError; error = "${msg}: $target" }
  }
  if (-not $pwdNow) { return $null }
  $parent = ''
  if ($pwdNow -ne '/') {
    $ix = $pwdNow.TrimEnd('/').LastIndexOf('/')
    $parent = if ($ix -le 0) { '/' } else { $pwdNow.Substring(0, $ix) }
  }
  $sortedDirs = @($dirs.ToArray() | Sort-Object)
  $filtJumps = @($jumps.ToArray() | Where-Object { $pwdNow -cne $_ })
  return @{
    pwd    = [string]$pwdNow
    parent = [string]$parent
    n_img  = [int]$nImg
    n_geo  = [int]$nGeo
    dirs   = [object[]]$sortedDirs
    jumps  = [object[]]$filtJumps
  }
}

function Hub-CloseProc($p) {
  if (-not $p) { return }
  try { if (-not $p.HasExited) { $p.Kill() } } catch {}
  try { $p.StandardInput.Close() } catch {}
}

function Start-HubSsh([string]$sshTarget, [string]$password, [string[]]$options, [string]$command) {
  $endpoint = Resolve-SshEndpoint $sshTarget
  $c = Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $c) { throw 'OpenSSH Client (ssh.exe) is not installed on Windows.' }
  $sArgs = @('-T', '-o', 'LogLevel=ERROR', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new') + $options
  $xEnv = $null; $askCmd = ''
  try {
    if ($password) {
      $sArgs += @('-o', 'NumberOfPasswordPrompts=1', '-o', 'PreferredAuthentications=publickey,keyboard-interactive,password')
      $askCmd = Get-AskpassCmd
      $xEnv = @{ PEEK_SSH_PASS = $password; SSH_ASKPASS = $askCmd; SSH_ASKPASS_REQUIRE = 'force'; DISPLAY = ':0' }
    } else {
      $sArgs += @('-o', 'BatchMode=yes')
    }
    $proc = New-Proc $c.Source ($sArgs + $endpoint.argv + $command) $true $xEnv
    return @{ proc = $proc; helper = $askCmd }
  } catch {
    Remove-AskpassCmd $askCmd
    throw
  }
}

function Get-HubSshError([string]$sshTarget, [string]$errTxt) {
  $result = @{
    ok = $false; need_password = $false; target_host = $sshTarget
    error = if ($errTxt) { $errTxt } else { "Could not connect to $sshTarget" }
  }
  # Only offer a password when ssh reports a compatible authentication method.
  if ($errTxt -match 'Permission denied\s*\(([^)\r\n]+)\)') {
    $methods = $Matches[1].Trim() -split '\s*,\s*'
    if ($methods -contains 'password' -or $methods -contains 'keyboard-interactive') {
      $result.need_password = $true
    } elseif ($methods -contains 'publickey') {
      $result.code = 'KEY_ONLY'
      $result.error = 'This server requires an SSH key. Check your private key or SSH agent.'
    }
  }
  return $result
}

function Hub-OpenSsh([string]$sshTarget, [string]$password) {
  $vport = Free-Port
  $options = @('-o', 'ServerAliveInterval=30', '-L', "${vport}:127.0.0.1:${vport}")
  try { $session = Start-HubSsh $sshTarget $password $options $REMOTE_LOOP }
  catch { return @{ ok = $false; need_password = $false; error = "$_" } }
  $proc = $session.proc
  try { $dirInfo = Hub-RemoteLs $proc '.' '' }
  catch { $dirInfo = $null }
  finally { Remove-AskpassCmd $session.helper }
  if ($dirInfo -and $dirInfo.error) {
    Hub-CloseProc $proc
    return $dirInfo
  }
  if ($dirInfo) {
    return @{ ok = $true; proc = $proc; port = $vport; dir = $dirInfo }
  }
  $errTxt = ''
  try { [void]$proc.WaitForExit(800) } catch {}
  Hub-CloseProc $proc
  try { $errTxt = ($proc.StandardError.ReadToEnd()).Trim() } catch {}
  return (Get-HubSshError $sshTarget $errTxt)
}

function Hub-Connect($request) {
  $res = $null
  try {
    $endpoint = Resolve-SshEndpoint ([string]$request.host).Trim() ([string]$request.user).Trim() ([string]$request.port).Trim()
    $finalHost = $endpoint.key
    if ($request.save_config) {
      if (-not $endpoint.user) { throw 'An SSH username is required to save a server.' }
      $alias = ([string]$request.alias).Trim()
      if (-not $alias) { $alias = $endpoint.address }
      if ($alias -cnotmatch '\A[A-Za-z0-9_][A-Za-z0-9._-]*\z') { throw 'Invalid SSH alias.' }
      $conflict = @{ ok = $false; code = 'ALIAS_CONFLICT'; error = "SSH alias '$alias' conflicts with an existing configuration. Choose a different alias." }
      if (Test-SshAliasConflict $alias $endpoint) { return $conflict }
    }
    $res = Hub-OpenSsh $endpoint.key ([string]$request.password)
    if (-not $res.ok) { return $res }
    if ($request.save_config) {
      if (-not (Add-SshConfigEntry $alias $endpoint)) {
        Hub-CloseProc $res.proc
        return $conflict
      }
      # A one-letter alias on its own looks like a Windows drive letter.
      $finalHost = if ($alias.Length -eq 1) { "$($endpoint.user)@$alias" } else { $alias }
    }
    $res.host = $finalHost
    $res.key_installed = $false
    if ($request.install_key) { $res.key_installed = Hub-InstallKey $res.proc }
    return $res
  } catch {
    if ($res) { Hub-CloseProc $res.proc }
    return @{ ok = $false; error = "$_" }
  }
}

function Hub-Setup([string]$h, [string]$password) {
  $session = $null; $sp = $null
  try {
    if ($h) {
      $session = Start-HubSsh $h $password @('-o', 'ClearAllForwardings=yes') $REMOTE
      $sp = $session.proc
      $b = [Text.Encoding]::UTF8.GetBytes((Get-RemoteSetup) + "`n")
      try { $sp.StandardInput.BaseStream.Write($b, 0, $b.Length) } catch [IO.IOException] {}
    } else {
      $lpy = Pick-LocalPy
      if (-not $lpy) {
        return @{ ok = $false; error = 'Python 3 is not installed. Install Python from https://www.python.org to view local slides.' }
      }
      $pre = @(); if ($lpy.Count -gt 1) { $pre = $lpy[1..($lpy.Count - 1)] }
      $sp = New-Proc $lpy[0] (@($pre) + @('-c', $INSTALL_CODE) + @($PACKAGES -split ' ')) $true
    }
    $sp.StandardInput.Close()
    # Drain both pipes during installation: pip can fill either buffer before exiting.
    $outTask = $sp.StandardOutput.ReadToEndAsync()
    $errTask = $sp.StandardError.ReadToEndAsync()
    if (-not $sp.WaitForExit(300000)) { throw 'Python package installation timed out.' }
    $logOut = ($outTask.Result + "`n" + $errTask.Result).Trim()
    if ($sp.ExitCode -eq 0) { return @{ ok = $true; log = $logOut } }
    if ($h -and $sp.ExitCode -eq 255) { return (Get-HubSshError $h $errTask.Result.Trim()) }
    return @{ ok = $false; error = "pip exited with code $($sp.ExitCode)"; log = $logOut }
  } catch {
    return @{ ok = $false; error = "$_" }
  } finally {
    Hub-CloseProc $sp
    if ($session) { Remove-AskpassCmd $session.helper }
  }
}

function Get-SharesCache {
  $fp = Join-Path $CONF_DIR 'shares_cache.json'
  if (-not (Test-Path -LiteralPath $fp)) { return @{} }
  try {
    $obj = ConvertFrom-Json ([IO.File]::ReadAllText($fp, [Text.Encoding]::UTF8))
    $ht = @{}
    if ($obj) {
      foreach ($prop in $obj.PSObject.Properties) { $ht[$prop.Name] = @($prop.Value) }
    }
    return $ht
  } catch { return @{} }
}

function Update-SharesCache([string]$h, $shares) {
  if (-not $h) { return }
  $cache = Get-SharesCache
  $clean = @()
  foreach ($s in @($shares)) {
    if ($s -and $s.id -and $s.url) {
      $clean += @{
        id = [string]$s.id; pid = [int]$s.pid; port = [int]$s.port
        url = [string]$s.url; urls = [object[]]@($s.urls)
        path = [string]$s.path; ann = [string]$s.ann; classes = [string]$s.classes
        created = [long]$s.created; host = $h; target = "${h}:$($s.path)"
      }
    }
  }
  if ($clean.Count -gt 0) { $cache[$h] = [object[]]$clean } else { [void]$cache.Remove($h) }
  try {
    if (-not (Test-Path -LiteralPath $CONF_DIR)) { [void](New-Item -ItemType Directory -Path $CONF_DIR -Force) }
    $fp = Join-Path $CONF_DIR 'shares_cache.json'
    [IO.File]::WriteAllText($fp, (ConvertTo-Json $cache -Depth 8 -Compress), (New-Object Text.UTF8Encoding($false)))
  } catch {}
}

function Get-StateShares {
  $out = @()
  $regFile = Join-Path $CONF_DIR 'shares.json'
  if (Test-Path -LiteralPath $regFile) {
    $lpy = Pick-LocalPy
    if ($lpy) {
      $pre = @(); if ($lpy.Count -gt 1) { $pre = $lpy[1..($lpy.Count - 1)] }
      $sp = $null
      try {
        $sp = New-Proc $lpy[0] (@($pre) + @('-u', $SERVER, '--share-ctl', 'list', '--share-json', '{}')) $true
        $sp.StandardInput.Close()
        if ($sp.WaitForExit(4000) -and $sp.ExitCode -eq 0) {
          $txt = ($sp.StandardOutput.ReadToEnd()).Trim()
          $last = ($txt -split "`r?`n")[-1]
          $parsed = ConvertFrom-Json $last
          foreach ($s in @($parsed.shares)) {
            if ($s -and $s.id) {
              $out += @{
                id = [string]$s.id; pid = [int]$s.pid; port = [int]$s.port
                url = [string]$s.url; urls = [object[]]@($s.urls)
                path = [string]$s.path; ann = [string]$s.ann; classes = [string]$s.classes
                created = [long]$s.created; host = ''; target = [string]$s.path
              }
            }
          }
        }
      } catch {} finally { Hub-CloseProc $sp }
    }
  }
  $cache = Get-SharesCache
  foreach ($hk in $cache.Keys) {
    foreach ($s in @($cache[$hk])) {
      if ($s -and $s.id -and $s.url) { $out += $s }
    }
  }
  # Keep the JSON array intact even when the pipeline has zero or one item.
  return ,@($out | Sort-Object { [long]$_.created } -Descending)
}

function Hub-Share($request, [string]$serverB64, $browserSession = $null) {
  $act = if ($request -and $request.action) { ([string]$request.action).Trim() } else { 'list' }
  if ($act -notin @('list', 'start', 'stop', 'rotate')) {
    return @{ ok = $false; error = "Invalid share action: $act" }
  }
  $tgt = if ($request -and $request.target) { ([string]$request.target).Trim() } else { '' }
  $h = if ($request -and $request.host) { ([string]$request.host).Trim() } else { '' }
  $tp = if ($request -and $request.path) { ([string]$request.path).Trim() } else { '' }
  if ($tgt -and -not $tp) {
    if (-not (Test-Path -LiteralPath $tgt) -and $tgt -match '^([^:/\\]{2,}):(.*)$') {
      if (-not $h) { $h = $Matches[1] }
      $tp = if ($Matches[2]) { $Matches[2] } else { '.' }
    } else {
      $tp = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($tgt)
    }
  }
  $ann = if ($request -and $request.ann) { ([string]$request.ann).Trim() } else { '' }
  if ($h -and $ann.StartsWith("${h}:")) { $ann = $ann.Substring($h.Length + 1) }
  $cls = if ($request -and $request.classes) { ([string]$request.classes).Trim() } else { '' }
  $sid = if ($request -and $request.id) { ([string]$request.id).Trim() } else { '' }
  $stopAll = [bool]($request -and $request.all)
  $prt = 0; if ($request -and $request.port) { [void][int]::TryParse([string]$request.port, [ref]$prt) }
  $pwStr = if ($request -and $request.password) { [string]$request.password } else { '' }
  $instKey = [bool]($request -and $request.install_key)

  $hint = ''
  if ($h) {
    try { $hint = (Resolve-SshEndpoint $h).address } catch { $hint = $h }
  }
  $ctlJson = ConvertTo-Json @{
    path = $tp; ann = $ann; classes = $cls; id = $sid; all = $stopAll; port = $prt; host_hint = $hint
  } -Compress

  $session = $null; $sp = $null
  try {
    if (-not $h) {
      $lpy = Pick-LocalPy
      if (-not $lpy) {
        if ($act -eq 'start') { return @{ ok = $false; missing_packages = 'pillow'; host = '' } }
        return @{ ok = $false; error = 'Python 3 is not installed.' }
      }
      $pre = @(); if ($lpy.Count -gt 1) { $pre = $lpy[1..($lpy.Count - 1)] }
      $sp = New-Proc $lpy[0] (@($pre) + @('-u', $SERVER, '--share-ctl', $act, '--share-json', $ctlJson)) $true
      $sp.StandardInput.Close()
    } else {
      $keyPrefix = ''
      if ($instKey) {
        $pub = Ensure-LocalPubKey
        if ($pub) {
          $qpub = Q $pub
          $keyPrefix = '(umask 077; mkdir -p "$HOME/.ssh"; touch "$HOME/.ssh/authorized_keys"; grep -qxF ' + $qpub + ' "$HOME/.ssh/authorized_keys" 2>/dev/null || printf "%s\n" ' + $qpub + ' >> "$HOME/.ssh/authorized_keys"); '
        }
      }
      $rcmd = $keyPrefix + 'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; exec "$PY" -u -c ' + (Q $SHARE_BOOT) + ' ' + (Q $act)
      # Reuse the folder browser's authenticated shell once, never the active viewer.
      if ($act -eq 'start' -and $browserSession -and $browserSession.Value -and
          $browserSession.Value.host -ceq $h -and -not $browserSession.Value.proc.HasExited) {
        $sp = $browserSession.Value.proc
        $browserSession.Value = $null
      } else {
        $session = Start-HubSsh $h $pwStr @('-o', 'ClearAllForwardings=yes') $REMOTE
        $sp = $session.proc
      }
      $payload = [Text.Encoding]::UTF8.GetBytes($rcmd + "`n" + $ctlJson + "`n" + $serverB64 + "`n")
      try { $sp.StandardInput.BaseStream.Write($payload, 0, $payload.Length) } catch [IO.IOException] {}
      $sp.StandardInput.Close()
    }
    $outTask = $sp.StandardOutput.ReadToEndAsync()
    $errTask = $sp.StandardError.ReadToEndAsync()
    if (-not $sp.WaitForExit(45000)) { throw 'HTTPS share request timed out.' }
    $outTxt = ($outTask.Result).Trim()
    $errTxt = ($errTask.Result).Trim()
    if ($h -and $sp.ExitCode -eq 255) { return (Get-HubSshError $h $errTxt) }
    $lines = @($outTxt -split "`r?`n" | Where-Object { $_.Trim() })
    if ($lines.Count -eq 0) { return @{ ok = $false; error = if ($errTxt) { $errTxt } else { 'Empty share response' } } }
    $lastLine = $lines[-1].Trim()
    if ($lastLine.StartsWith('DUSK_VIEW_ERROR')) {
      return @{ ok = $false; error = ($lastLine -replace '^DUSK_VIEW_ERROR\s*', '').Trim() }
    }
    $parsed = ConvertFrom-Json $lastLine
    $res = @{ ok = [bool]$parsed.ok }
    if ($parsed.error) { $res.error = [string]$parsed.error }
    if ($parsed.code) { $res.code = [string]$parsed.code }
    if ($parsed.log) { $res.log = [string]$parsed.log }
    if ($parsed.missing_packages) { $res.missing_packages = [string]$parsed.missing_packages; $res.host = $h }
    if ($parsed.reused) { $res.reused = $true }
    if ($parsed.stopped) { $res.stopped = [object[]]@($parsed.stopped) }
    if ($parsed.share) {
      $s = $parsed.share
      $res.share = @{
        id = [string]$s.id; pid = [int]$s.pid; port = [int]$s.port
        url = [string]$s.url; urls = [object[]]@($s.urls)
        path = [string]$s.path; ann = [string]$s.ann; classes = [string]$s.classes
        created = [long]$s.created; host = $h
        target = if ($h) { "${h}:$($s.path)" } else { [string]$s.path }
      }
    }
    if ($null -ne $parsed.shares) {
      $arr = @()
      foreach ($s in @($parsed.shares)) {
        if ($s -and $s.id) {
          $arr += @{
            id = [string]$s.id; pid = [int]$s.pid; port = [int]$s.port
            url = [string]$s.url; urls = [object[]]@($s.urls)
            path = [string]$s.path; ann = [string]$s.ann; classes = [string]$s.classes
            created = [long]$s.created; host = $h
            target = if ($h) { "${h}:$($s.path)" } else { [string]$s.path }
          }
        }
      }
      $res.shares = [object[]]$arr
      if ($res.ok -and $h) { Update-SharesCache $h $arr }
    }
    if ($res.ok -and $act -eq 'start' -and $tp) {
      $shown = if ($h) { "${h}:$tp" } else { $tp }
      Save-Session $shown $ann $cls
    }
    return $res
  } catch {
    return @{ ok = $false; error = "$_" }
  } finally {
    Hub-CloseProc $sp
    if ($session) { Remove-AskpassCmd $session.helper }
  }
}

function Hub-InstallKey($proc) {
  $pub = Ensure-LocalPubKey
  if (-not $pub) { return $false }
  $qpub = Q $pub
  $cmd = '(umask 077; mkdir -p "$HOME/.ssh"; touch "$HOME/.ssh/authorized_keys"; grep -qxF ' + $qpub + ' "$HOME/.ssh/authorized_keys" 2>/dev/null || printf "%s\n" ' + $qpub + ' >> "$HOME/.ssh/authorized_keys"; printf "PEEK_KEY_OK\n")'
  try {
    $b = [Text.Encoding]::UTF8.GetBytes($cmd + "`n")
    $proc.StandardInput.BaseStream.Write($b, 0, $b.Length)
    $proc.StandardInput.BaseStream.Flush()
    while ($true) {
      $ln = $proc.StandardOutput.ReadLine()
      if ($null -eq $ln) { return $false }
      if ($ln.Trim() -eq 'PEEK_KEY_OK') { return $true }
    }
  } catch { return $false }
}

function Hub-SendHttp($stream, [int]$code, [string]$ctype, [byte[]]$bodyBytes, [string]$setCookie = '') {
  $status = switch ($code) { 200 { '200 OK' } 400 { '400 Bad Request' } 403 { '403 Forbidden' } 404 { '404 Not Found' } default { "$code Error" } }
  $hdr = "HTTP/1.1 $status`r`nContent-Type: $ctype`r`nContent-Length: $($bodyBytes.Length)`r`nCache-Control: no-store`r`nConnection: close`r`n"
  if ($setCookie) { $hdr += "Set-Cookie: $setCookie`r`n" }
  $hdr += "`r`n"
  $hb = [Text.Encoding]::ASCII.GetBytes($hdr)
  $stream.Write($hb, 0, $hb.Length)
  if ($bodyBytes.Length -gt 0) { $stream.Write($bodyBytes, 0, $bodyBytes.Length) }
  $stream.Flush()
}

function Hub-SendJson($stream, [int]$code, $obj) {
  $json = ConvertTo-Json -InputObject $obj -Depth 8 -Compress
  Hub-SendHttp $stream $code 'application/json; charset=utf-8' ([Text.Encoding]::UTF8.GetBytes($json))
}

function Start-HubDaemon {
  $script:NO_WIN = $true
  if (-not (Test-Path -LiteralPath $CONF_DIR)) { [void](New-Item -ItemType Directory -Path $CONF_DIR -Force) }
  if (-not (Test-Path -LiteralPath $HUB_HTML)) { exit 2 }
  $serverB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($SERVER))
  $token = [Guid]::NewGuid().ToString('N') + [Guid]::NewGuid().ToString('N').Substring(0, 16)
  $listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
  $listener.Start()
  $hubPort = $listener.LocalEndpoint.Port
  $hubUrl = "http://127.0.0.1:$hubPort/?t=$token"
  $hubJsonPath = Join-Path $CONF_DIR 'hub.json'
  $metaJson = ConvertTo-Json @{ port = $hubPort; pid = $PID; token = $token; url = $hubUrl; version = $VERSION } -Compress
  [IO.File]::WriteAllText($hubJsonPath, $metaJson, (New-Object Text.UTF8Encoding($false)))

  $preSsh = $null
  $viewer = $null
  $viewerInT = $null
  $clients = @{}
  $everConnected = $false
  $bootTs = [DateTime]::UtcNow
  $byeTs = $null

  $buildState = {
    $pinObj = $null
    if (Test-Path -LiteralPath $PINNED_FILE) {
      try {
        $pl = [IO.File]::ReadAllLines($PINNED_FILE, [Text.Encoding]::UTF8)
        if ($pl.Count -gt 0 -and $pl[0]) {
          $pp = $pl[0] -split "`t", 3
          if ($pp[0]) {
            $pinObj = @{
              target  = $pp[0]
              ann     = if ($pp.Count -ge 2) { $pp[1] } else { '' }
              classes = if ($pp.Count -ge 3) { $pp[2] } else { '' }
            }
          }
        }
      } catch {}
    }
    $recArr = @()
    foreach ($r in @(Read-Sessions)) {
      $recArr += @{ ts = [long]$r.Ts; target = [string]$r.Target; ann = [string]$r.Ann; classes = [string]$r.Classes }
    }
    $hostArr = @()
    foreach ($h in @(Get-SshHosts)) {
      $hostArr += @{ alias = [string]$h.Alias; detail = [string]$h.Detail; source = [string]$h.Source }
    }
    $actObj = $null
    if ($viewer -and $viewer.proc -and -not $viewer.proc.HasExited) {
      $actObj = @{ url = $viewer.url; target = $viewer.target; ann = $viewer.ann; classes = $viewer.classes }
    }
    $homeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    return @{
      version    = [string]$VERSION
      platform   = 'windows'
      pinned     = $pinObj
      recent     = [object[]]$recArr
      hosts      = [object[]]$hostArr
      shares     = (Get-StateShares)
      active     = $actObj
      local_home = [string]$homeDir
    }
  }

  try {
    while ($true) {
      if (-not $listener.Pending()) {
        $now = [DateTime]::UtcNow
        $stale = @($clients.Keys | Where-Object { ($now - $clients[$_]).TotalSeconds -gt 25 })
        foreach ($sk in $stale) { $clients.Remove($sk) }
        if ($clients.Count -gt 0) {
          $everConnected = $true; $byeTs = $null
        } elseif (-not $everConnected) {
          if (($now - $bootTs).TotalSeconds -gt 60) { break }
        } else {
          if ($null -eq $byeTs) { $byeTs = $now }
          elseif (($now - $byeTs).TotalSeconds -gt 8) { break }
        }
        Start-Sleep -Milliseconds 40
        continue
      }

      $client = $listener.AcceptTcpClient()
      try {
        $client.ReceiveTimeout = 5000; $client.SendTimeout = 10000
        $stream = $client.GetStream()
        $ms = New-Object IO.MemoryStream
        $buf = New-Object byte[] 8192
        $hdrEnd = -1
        while ($hdrEnd -lt 0) {
          $r = $stream.Read($buf, 0, $buf.Length)
          if ($r -le 0) { break }
          $ms.Write($buf, 0, $r)
          $arr = $ms.ToArray()
          for ($bi = 0; $bi -le $arr.Length - 4; $bi++) {
            if ($arr[$bi] -eq 13 -and $arr[$bi + 1] -eq 10 -and $arr[$bi + 2] -eq 13 -and $arr[$bi + 3] -eq 10) {
              $hdrEnd = $bi + 4; break
            }
          }
          if ($ms.Length -gt 65536) { break }
        }
        if ($hdrEnd -lt 0) { continue }
        $allBytes = $ms.ToArray()
        $hdrTxt = [Text.Encoding]::ASCII.GetString($allBytes, 0, $hdrEnd - 4)
        $hLines = $hdrTxt -split "`r`n"
        $reqParts = $hLines[0] -split ' '
        if ($reqParts.Count -lt 2) { continue }
        $method = $reqParts[0].ToUpperInvariant()
        $rawTarget = $reqParts[1]
        $qIdx = $rawTarget.IndexOf('?')
        $uPath = if ($qIdx -ge 0) { $rawTarget.Substring(0, $qIdx) } else { $rawTarget }
        $qStr = if ($qIdx -ge 0) { $rawTarget.Substring($qIdx + 1) } else { '' }
        $qMap = Parse-Query $qStr

        $hdrs = @{}
        for ($hi = 1; $hi -lt $hLines.Count; $hi++) {
          $ci = $hLines[$hi].IndexOf(':')
          if ($ci -gt 0) {
            $hdrs[$hLines[$hi].Substring(0, $ci).Trim().ToLowerInvariant()] = $hLines[$hi].Substring($ci + 1).Trim()
          }
        }
        $cLen = 0
        if ($hdrs.ContainsKey('content-length')) { [void][int]::TryParse($hdrs['content-length'], [ref]$cLen) }
        while (($ms.Length - $hdrEnd) -lt $cLen) {
          $r = $stream.Read($buf, 0, $buf.Length)
          if ($r -le 0) { break }
          $ms.Write($buf, 0, $r)
        }
        $allBytes = $ms.ToArray()
        $availBody = [Math]::Max(0, [Math]::Min($cLen, $allBytes.Length - $hdrEnd))
        $bodyTxt = if ($availBody -gt 0) { [Text.Encoding]::UTF8.GetString($allBytes, $hdrEnd, $availBody) } else { '' }

        if ($uPath -eq '/api/hub/health') {
          Hub-SendJson $stream 200 @{ ok = $true; pid = $PID }
          continue
        }

        $authed = ($hdrs['x-peek-token'] -eq $token) -or ($qMap['t'] -eq $token)
        if (-not $authed -and $hdrs.ContainsKey('cookie')) {
          if ($hdrs['cookie'] -match "(?:^|;\s*)peek_tok=([^;]+)") {
            if ($Matches[1].Trim() -eq $token) { $authed = $true }
          }
        }
        if (-not $authed) {
          Hub-SendJson $stream 403 @{ error = 'forbidden' }
          continue
        }

        if ($method -eq 'GET') {
          if ($uPath -eq '/' -or $uPath -eq '/index.html') {
            $htmlTxt = ([IO.File]::ReadAllText($HUB_HTML, [Text.Encoding]::UTF8)).Replace('__PEEK_TOKEN__', $token)
            $hb = [Text.Encoding]::UTF8.GetBytes($htmlTxt)
            Hub-SendHttp $stream 200 'text/html; charset=utf-8' $hb "peek_tok=$token; HttpOnly; SameSite=Strict; Path=/"
          } elseif ($uPath -eq '/api/hub/state') {
            Hub-SendJson $stream 200 (& $buildState)
          } else {
            Hub-SendJson $stream 404 @{ error = 'not found' }
          }
          continue
        }

        if ($hdrs.ContainsKey('origin')) {
          try {
            $oh = ([Uri]$hdrs['origin']).Host
            if ($oh -notin @('127.0.0.1', 'localhost', '::1')) {
              Hub-SendJson $stream 403 @{ error = 'cross-origin blocked' }
              continue
            }
          } catch {}
        }

        $req = $null
        if ($bodyTxt) { try { $req = ConvertFrom-Json $bodyTxt } catch { $req = $null } }

        if ($uPath -eq '/api/hub/ping') {
          $cid = if ($req -and $req.cid) { [string]$req.cid } else { 'default' }
          $clients[$cid] = [DateTime]::UtcNow
          $everConnected = $true; $byeTs = $null
          Hub-SendJson $stream 200 @{ ok = $true }
          continue
        }

        if ($uPath -eq '/api/hub/bye') {
          $cid = if ($qMap['cid']) { [string]$qMap['cid'] } elseif ($req -and $req.cid) { [string]$req.cid } else { '' }
          if ($cid) { $clients.Remove($cid) }
          if ($clients.Count -eq 0) { $byeTs = [DateTime]::UtcNow }
          Hub-SendJson $stream 200 @{ ok = $true }
          continue
        }

        if ($uPath -eq '/api/hub/session') {
          $act = if ($req) { [string]$req.action } else { '' }
          if ($act -eq 'pin' -and $req.target) {
            Save-Pinned ([string]$req.target) ([string]$req.ann) ([string]$req.classes)
          } elseif ($act -eq 'unpin') {
            Remove-Item -LiteralPath $PINNED_FILE -Force -ErrorAction SilentlyContinue
          } elseif ($act -eq 'delete') {
            $wantT = [string]$req.target; $wantA = [string]$req.ann
            $keep = @(Read-Sessions | Where-Object { -not ($_.Target -eq $wantT -and $_.Ann -eq $wantA) })
            Write-Sessions $keep
            if (Test-Path -LiteralPath $PINNED_FILE) {
              try {
                $pl = [IO.File]::ReadAllLines($PINNED_FILE, [Text.Encoding]::UTF8)
                if ($pl.Count -gt 0) {
                  $pp = $pl[0] -split "`t", 3
                  if ($pp[0] -eq $wantT -and (($pp.Count -lt 2 -and -not $wantA) -or $pp[1] -eq $wantA)) {
                    Remove-Item -LiteralPath $PINNED_FILE -Force -ErrorAction SilentlyContinue
                  }
                }
              } catch {}
            }
          } elseif ($act -eq 'stop') {
            if ($viewer) { Hub-CloseProc $viewer.proc; $viewer = $null; $viewerInT = $null }
          }
          Hub-SendJson $stream 200 (& $buildState)
          continue
        }

        if ($uPath -eq '/api/hub/connect') {
          $res = Hub-Connect $req
          if ($clients.Count -gt 0) { foreach ($ck in @($clients.Keys)) { $clients[$ck] = [DateTime]::UtcNow } }
          if (-not $res.ok) { Hub-SendJson $stream 200 $res; continue }
          if ($preSsh) { Hub-CloseProc $preSsh.proc }
          $preSsh = @{ proc = $res.proc; host = $res.host; port = $res.port }
          Hub-SendJson $stream 200 @{ ok = $true; host = $res.host; key_installed = $res.key_installed; dir = $res.dir }
          continue
        }

        if ($uPath -eq '/api/hub/ls') {
          $h = if ($req -and $req.host) { ([string]$req.host).Trim() } else { '' }
          $ps = if ($req -and $req.path) { ([string]$req.path).Trim() } else { '' }
          $mk = if ($req -and $req.mkdir) { ([string]$req.mkdir).Trim() } else { '' }
          if (-not $h) {
            Hub-SendJson $stream 200 (Hub-LocalResult $ps $mk)
            continue
          }
          if (-not $preSsh -or $preSsh.host -cne $h -or $preSsh.proc.HasExited) {
            if ($preSsh) { Hub-CloseProc $preSsh.proc; $preSsh = $null }
            $res = Hub-OpenSsh $h ''
            if (-not $res.ok) { Hub-SendJson $stream 200 $res; continue }
            $preSsh = @{ proc = $res.proc; host = $h; port = $res.port }
          }
          $d = $null
          try { $d = Hub-RemoteLs $preSsh.proc $ps $mk } catch { $d = $null }
          if ($d -and $d.error) { Hub-SendJson $stream 200 $d; continue }
          if (-not $d) {
            Hub-CloseProc $preSsh.proc; $preSsh = $null
            Hub-SendJson $stream 200 @{ ok = $false; error = "Connection to $h lost" }
            continue
          }
          Hub-SendJson $stream 200 @{ ok = $true; dir = $d }
          continue
        }

        if ($uPath -eq '/api/hub/open') {
          $tgt = if ($req -and $req.target) { ([string]$req.target).Trim() } else { '' }
          $ann = if ($req -and $req.ann) { ([string]$req.ann).Trim() } else { '' }
          $cls = if ($req -and $req.classes) { ([string]$req.classes).Trim() } else { '' }
          $doPin = [bool]($req -and $req.pin)
          $pwStr = if ($req -and $req.password) { [string]$req.password } else { '' }
          $instKey = [bool]($req -and $req.install_key)
          if (-not $tgt) { Hub-SendJson $stream 400 @{ ok = $false; error = 'no target specified' }; continue }

          $h = ''; $tp = $tgt
          if (-not (Test-Path -LiteralPath $tgt -ErrorAction SilentlyContinue) -and $tgt -match '^([^:/\\]{2,}):(.*)$') {
            $h = $Matches[1]; $tp = if ($Matches[2]) { $Matches[2] } else { '.' }
          }

          if ($viewer) { Hub-CloseProc $viewer.proc; $viewer = $null; $viewerInT = $null }
          $vproc = $null; $vport = 0

          if (-not $h) {
            if (-not (Test-Path -LiteralPath $tp)) {
              Hub-SendJson $stream 200 @{ ok = $false; error = "No such local folder: $tp" }; continue
            }
            $tp = (Resolve-Path -LiteralPath $tp).ProviderPath
            $lpy = Pick-LocalPy
            if (-not $lpy) {
              Hub-SendJson $stream 200 @{ ok = $false; missing_packages = 'python3 + pillow'; host = '' }; continue
            }
            $vport = Free-Port
            $pre = @(); if ($lpy.Count -gt 1) { $pre = $lpy[1..($lpy.Count - 1)] }
            $locArgs = @($pre) + @('-u', $SERVER, '--port', "$vport", '--brand', 'Peek', '--path', $tp)
            if ($ann) {
              $ann = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ann)
              $locArgs += @('--outlines', $ann)
            }
            if ($cls) { $locArgs += @('--classes', $cls) }
            $vproc = New-Proc $lpy[0] $locArgs $true
          } else {
            if ($ann.StartsWith("${h}:")) { $ann = $ann.Substring($h.Length + 1) }
            $ps = $null
            if ($preSsh -and $preSsh.host -ceq $h -and -not $preSsh.proc.HasExited) {
              $ps = $preSsh; $preSsh = $null
            } else {
              if ($preSsh) { Hub-CloseProc $preSsh.proc; $preSsh = $null }
              $res = Hub-OpenSsh $h $pwStr
              if ($clients.Count -gt 0) { foreach ($ck in @($clients.Keys)) { $clients[$ck] = [DateTime]::UtcNow } }
              if (-not $res.ok) { Hub-SendJson $stream 200 $res; continue }
              if ($instKey) { [void](Hub-InstallKey $res.proc) }
              $ps = @{ proc = $res.proc; host = $h; port = $res.port }
            }
            $vproc = $ps.proc; $vport = $ps.port
            $ovA = ''
            if ($ann) { $ovA += ' --outlines ' + (Q $ann) }
            if ($cls) { $ovA += ' --classes ' + (Q $cls) }
            $line = 'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; exec "$PY" -u -c ' + (Q $BOOT) +
                    " --port $vport --brand Peek --path " + (Q $tp) + $ovA
            $pb = [Text.Encoding]::UTF8.GetBytes($line + "`n" + $serverB64 + "`n")
            try { $viewerInT = $vproc.StandardInput.BaseStream.WriteAsync($pb, 0, $pb.Length) }
            catch {
              Hub-CloseProc $vproc
              Hub-SendJson $stream 200 @{ ok = $false; error = "Failed sending viewer to ${h}: $_" }; continue
            }
          }

          $stLine = ''
          $dl = (Get-Date).AddSeconds(45)
          $rdT = $vproc.StandardOutput.ReadLineAsync()
          while ((Get-Date) -lt $dl) {
            if ($rdT.IsCompleted) {
              $ln = $null; try { $ln = $rdT.Result } catch {}
              if ($null -eq $ln) { break }
              if ($ln -match '^DUSK_VIEW_(READY|MISSING|ERROR)') { $stLine = $ln.Trim(); break }
              $rdT = $vproc.StandardOutput.ReadLineAsync()
            } elseif ($vproc.HasExited) { break }
            else { Start-Sleep -Milliseconds 60 }
          }
          if ($clients.Count -gt 0) { foreach ($ck in @($clients.Keys)) { $clients[$ck] = [DateTime]::UtcNow } }

          if ($stLine -match '^DUSK_VIEW_READY') {
            $shown = if ($h) { "${h}:$tp" } else { $tp }
            Save-Session $shown $ann $cls
            if ($doPin) { Save-Pinned $shown $ann $cls }
            $vurl = "http://127.0.0.1:$vport/"
            $viewer = @{ proc = $vproc; url = $vurl; target = $shown; ann = $ann; classes = $cls }
            Hub-SendJson $stream 200 @{ ok = $true; url = $vurl; target = $shown; ann = $ann }
            continue
          }
          if ($stLine -match '^DUSK_VIEW_MISSING') {
            Hub-CloseProc $vproc
            $pkgs = ($stLine -replace '^DUSK_VIEW_MISSING\s*', '').Trim()
            Hub-SendJson $stream 200 @{ ok = $false; missing_packages = $pkgs; host = $h }
            continue
          }
          $eMsg = if ($stLine -match '^DUSK_VIEW_ERROR') { ($stLine -replace '^DUSK_VIEW_ERROR\s*', '').Trim() } else { 'Viewer did not start' }
          Hub-CloseProc $vproc
          $eLog = ''; try { $eLog = ($vproc.StandardError.ReadToEnd()).Trim() } catch {}
          Hub-SendJson $stream 200 @{ ok = $false; error = $eMsg; log = $eLog }
          continue
        }

        if ($uPath -eq '/api/hub/setup') {
          $h = if ($req -and $req.host) { ([string]$req.host).Trim() } else { '' }
          $pwStr = if ($req -and $req.password) { [string]$req.password } else { '' }
          $result = Hub-Setup $h $pwStr
          if ($clients.Count -gt 0) { foreach ($ck in @($clients.Keys)) { $clients[$ck] = [DateTime]::UtcNow } }
          Hub-SendJson $stream 200 $result
          continue
        }

        if ($uPath -eq '/api/hub/share') {
          $result = Hub-Share $req $serverB64 ([ref]$preSsh)
          if ($clients.Count -gt 0) { foreach ($ck in @($clients.Keys)) { $clients[$ck] = [DateTime]::UtcNow } }
          Hub-SendJson $stream 200 $result
          continue
        }

        Hub-SendJson $stream 404 @{ error = 'unknown endpoint' }
      } catch {} finally {
        try { $client.Close() } catch {}
      }
    }
  } finally {
    try { $listener.Stop() } catch {}
    if ($preSsh) { Hub-CloseProc $preSsh.proc }
    if ($viewer) { Hub-CloseProc $viewer.proc }
    try {
      if (Test-Path -LiteralPath $hubJsonPath) {
        $curMeta = ConvertFrom-Json ([IO.File]::ReadAllText($hubJsonPath, [Text.Encoding]::UTF8))
        if ($curMeta.pid -eq $PID) { Remove-Item -LiteralPath $hubJsonPath -Force -ErrorAction SilentlyContinue }
      }
    } catch {}
  }
  exit 0
}

function Get-RunningHub {
  $path = Join-Path $CONF_DIR 'hub.json'
  if (-not (Test-Path -LiteralPath $path)) { return }
  try {
    $meta = ConvertFrom-Json ([IO.File]::ReadAllText($path, [Text.Encoding]::UTF8))
    if ($meta.version -ne $VERSION -or $meta.url -ne "http://127.0.0.1:$($meta.port)/?t=$($meta.token)") { return }
    $hc = Invoke-RestMethod -UseBasicParsing -Uri "http://127.0.0.1:$($meta.port)/api/hub/health" -TimeoutSec 1 -ErrorAction Stop
    if ($hc.ok -and $hc.pid -eq $meta.pid) { return $meta.url }
  } catch { return }  # a stale or partially written hub.json
}

function Invoke-AppLauncher {
  $ErrorActionPreference = 'Stop'
  foreach ($file in $SERVER, $HUB_HTML) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing $file. Reinstall Peek." }
  }
  $url = Get-RunningHub
  if (-not $url) {
    $psExe = Join-Path $PSHOME 'powershell.exe'
    if (-not (Test-Path -LiteralPath $psExe)) { $psExe = 'powershell.exe' }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $psExe
    $psi.Arguments = (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', $PSCommandPath, '--hub-daemon') | ForEach-Object { WinArg $_ }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $dProc = [Diagnostics.Process]::Start($psi)
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
      $url = Get-RunningHub
      if ($url -or $dProc.HasExited) { break }
      Start-Sleep -Milliseconds 100
    }
    if (-not $url) { throw "Peek App Hub could not start. Check write access to $CONF_DIR and reinstall Peek." }
  }
  if ($OPEN) { Open-AppWindow $url } else { Say $url }
}

if ($HUB_DAEMON) { Start-HubDaemon }
if ($UNPIN) {
  Remove-Item -LiteralPath $PINNED_FILE -Force -ErrorAction SilentlyContinue
  Ok "Unpinned default workspace (running 'peek' will show the workspace picker)."
  exit 0
}
if ($SETUP) { exit (Setup $SETUP_HOST) }
if ($SHARE_MODE) {
  if (-not (Test-Path -LiteralPath $SERVER)) { Err 'peek_server.py not found next to peek.ps1'; exit 1 }
  if ($SHARE_MODE -eq 'start') {
    if ($RECENT -or ($LAST -and $TARGET)) { Err 'Use peek --share DIR or peek --share --last.'; exit 1 }
    if ($LAST) {
      # Reuse only the slide path. Never inherit write access from history.
      $rows = @(Read-Sessions)
      if ($rows.Count -eq 0 -or [string]::IsNullOrWhiteSpace($rows[0].Target) -or
          $rows[0].Target -match '^[^:/\\]{2,}:\s*$') {
        Err 'No recent slides folder.'; exit 1
      }
      $TARGET = $rows[0].Target
    }
  }
  $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($SERVER))
  $reqObj = [PSCustomObject]@{
    action  = $SHARE_MODE
    target  = if ($SHARE_MODE -eq 'start') { if ($TARGET) { $TARGET } else { '.' } } else { '' }
    host    = if ($SHARE_MODE -ne 'start') { $TARGET } else { '' }
    ann     = $OUTLINES
    classes = $CLASSES
    id      = if ($SHARE_ID -eq 'all') { '' } else { $SHARE_ID }
    all     = [bool]($SHARE_ID -eq 'all' -or ($SHARE_MODE -eq 'stop' -and -not $SHARE_ID))
    port    = $SHARE_PORT
  }
  $res = Hub-Share $reqObj $b64
  $shareHost = if ($res.share.host) { $res.share.host } else { $res.host }
  $serverArg = if (-not $shareHost) { '' } elseif ($shareHost.Contains('$')) { " '$shareHost'" } else { " $shareHost" }
  if ($res.missing_packages) { Err "Install missing packages with peek --setup$serverArg"; exit 1 }
  if (-not $res.ok) { Err ($res.error); exit 1 }
  if ($SHARE_MODE -eq 'start') {
    $s = $res.share
    $access = if ($s.ann) { "annotations in $($s.ann)" } else { 'view only' }
    Ok "Sharing $($s.path) ($access)"
    Say "    $($s.url)"
    Say "    Stop with peek --unshare $($s.id)$serverArg"
  } elseif ($SHARE_MODE -eq 'stop') {
    $cnt = if ($res.stopped) { @($res.stopped).Count } else { 0 }
    Ok "Stopped $cnt HTTPS share(s)."
  } else {
    $arr = @($res.shares)
    if ($arr.Count -eq 0) { Say '  No active HTTPS shares.' }
    foreach ($s in $arr) {
      $al = if ($s.ann) { $s.ann } else { 'view-only' }
      Say "  [$($s.id)] $($s.url)  ->  $($s.path)  (ann: $al)"
    }
  }
  exit 0
}
$interactive = $true
try { $interactive = (-not [Console]::IsInputRedirected) -and (-not [Console]::IsOutputRedirected) } catch {}
if ($APP_MODE -or (-not $TARGET -and -not $LAST -and -not $RECENT -and -not $PIN -and -not $UNPIN -and -not $CLI_MODE -and -not $env:PEEK_NO_FZF -and (Test-Path -LiteralPath $HUB_HTML))) {
  try { Invoke-AppLauncher }
  catch {
    $message = "Peek could not start. $_"
    Err $message
    if ($DESKTOP -and $OPEN) {
      Add-Type -AssemblyName System.Windows.Forms
      [void][System.Windows.Forms.MessageBox]::Show($message, 'Peek')
    }
    exit 1
  }
  exit 0
}
if (-not (Test-Path -LiteralPath $SERVER)) { Err 'peek_server.py not found next to peek.ps1 - reinstall with install.ps1'; exit 1 }
if ($LAST) {
  $rows = @(Read-Sessions)
  if ($rows.Count -eq 0) { Err 'no recent peek sessions recorded yet'; exit 1 }
  Apply-SessionRow $rows[0]
} elseif ($RECENT) {
  if ($interactive) { Pick-Session } else { Usage; exit 1 }
} elseif (-not $TARGET) {
  if (-not $PIN -and (Load-Pinned)) {
    $pnote = $TARGET; if ($OUTLINES) { $pnote += "  [ann: $OUTLINES]" }
    Dim "Pinned workspace: $pnote  ('peek -r' to switch, 'peek --unpin' to clear)"
  } elseif ($interactive) {
    Pick-Session
  } else {
    Usage; exit 1
  }
} elseif (-not (Test-Path -LiteralPath $TARGET) -and $TARGET -notmatch '[:/\\]' -and $interactive -and (Test-KnownSshHost $TARGET)) {
  Invoke-WorkspaceWizard $TARGET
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

function Open-Url($u) {
  Open-AppWindow $u
}

$P = $null; $inT = $null; $outT = $null; $errT = $null; $ERRS = New-Object System.Collections.Generic.List[string]

function Start-Viewer([int]$port) {
  $script:ERRS.Clear()
  $script:inT = $null
  if ($HOSTNAME_) {
    if ($script:PRE_SSH -and -not $script:PRE_SSH.HasExited -and $script:PRE_HOST -eq $HOSTNAME_ -and $script:PRE_PORT -eq $port) {
      $script:P = $script:PRE_SSH
      $script:PRE_SSH = $null
    } else {
      $endpoint = Resolve-SshEndpoint $HOSTNAME_
      $sshArgs = @('-T', '-o', 'ServerAliveInterval=30', '-o', 'LogLevel=ERROR',
                   '-L', "${port}:127.0.0.1:${port}") + $endpoint.argv + $REMOTE
      $script:P = New-Proc $SSH $sshArgs $true
    }
    $line = 'PEEK_PY=' + (Q $PYTHON) + '; ' + $PICK_PY + '; exec "$PY" -u -c ' + (Q $BOOT) +
            " --port $port --brand Peek --path " + (Q $TPATH) + $OVARGS
    $payloadBytes = [Text.Encoding]::UTF8.GetBytes($line + "`n" + $B64 + "`n")
    try {
      $script:inT = $script:P.StandardInput.BaseStream.WriteAsync($payloadBytes, 0, $payloadBytes.Length)
    } catch {}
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
    try { if (-not $script:P.HasExited) { $script:P.Kill() } } catch {}
    try { $script:P.StandardInput.Close() } catch {}
    $script:P = $null
    $script:inT = $null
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
      $PORT = if ($script:PRE_SSH -and -not $script:PRE_SSH.HasExited -and $attempt -eq 1 -and $script:PRE_PORT -gt 0) { $script:PRE_PORT } else { Free-Port }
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
      if ($PIN) {
        Save-Pinned $shown $OUTLINES $CLASSES
        $pnote = $shown; if ($OUTLINES) { $pnote += "  [ann: $OUTLINES]" }
        Ok "Pinned default workspace: $pnote"
      }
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
  if ($script:PRE_SSH) {
    try { if (-not $script:PRE_SSH.HasExited) { $script:PRE_SSH.Kill() } } catch {}
    try { $script:PRE_SSH.StandardInput.Close() } catch {}
  }
  if ($keys) { try { [Console]::TreatControlCAsInput = $false } catch {} }
  if ($enc) { try { [Console]::OutputEncoding = $enc } catch {} }
}
