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

  ${BLUE}peek$N                            open pinned workspace, or pick server & browse folders interactively
  ${BLUE}peek --pin$N                      pick (or pass) a slides + annotations folder and fix it as default
  ${BLUE}peek -l$N                         reopen your most recent workspace right away
  ${BLUE}peek server$N                     interactively browse folders on a server from ~/.ssh/config
  ${BLUE}peek server:/path/to/slides -a /path/to/annotations$N
                                  browse a server folder with auto-saved annotations
  ${BLUE}peek C:\local\folder$N            a folder or image on this computer
  ${BLUE}peek --setup [server]$N           install the Python packages it needs (pip --user)

  server = anything ssh understands: a name from ~/.ssh/config, or user@host
  In the browser: scroll to zoom $DOT drag to pan $DOT r rotate $DOT x/y flip $DOT e annotate $DOT Ctrl-C here to stop

  Options: -a, --annotations DIR   save working annotations in DIR/<image>.geojson
                                   (backups & remembered classes stay in DIR/.peek/; alias: --outlines)
           --classes A,B,C         classes for keys 1-9 (remembered in DIR/.peek/project.json)
           --pin / --unpin         fix a default workspace for bare 'peek' / clear the fixed default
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

function Get-SshHosts {
  $gitSkip = @{ 'github.com' = 1; 'ssh.github.com' = 1; 'gitlab.com' = 1; 'bitbucket.org' = 1; 'gitee.com' = 1; 'vs-ssh.visualstudio.com' = 1 }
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
  foreach ($cand in $cfgCandidates) {
    if (-not $cand -or -not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
    $realC = (Resolve-Path -LiteralPath $cand).ProviderPath
    if ($seenFiles.ContainsKey($realC.ToLowerInvariant())) { continue }
    $seenFiles[$realC.ToLowerInvariant()] = $true
    $files.Add($realC)
    $sshDir = Split-Path -Parent $realC
    foreach ($raw in [IO.File]::ReadAllLines($realC)) {
      $l = ($raw.Trim([char]0xFEFF) -replace '\s*#.*$', '').Trim()
      if ($l -match '^(?i)Include\s+(.+)$') {
        foreach ($tok in ($Matches[1] -split '\s+')) {
          $t = $tok.Trim('"')
          if (-not $t) { continue }
          $baseHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
          $pat = if ($t.StartsWith('~/') -or $t.StartsWith('~\')) { Join-Path $baseHome $t.Substring(2) }
                 elseif ([IO.Path]::IsPathRooted($t)) { $t } else { Join-Path $sshDir $t }
          foreach ($incFile in @(Get-ChildItem -Path $pat -File -ErrorAction SilentlyContinue)) {
            $rf = $incFile.FullName
            if (-not $seenFiles.ContainsKey($rf.ToLowerInvariant())) {
              $seenFiles[$rf.ToLowerInvariant()] = $true
              $files.Add($rf)
            }
          }
        }
      }
    }
  }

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
        $curAliases = @($v -split '\s+' | Where-Object { $_ -and $_ -notmatch '[*?!]' })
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
          if ($drv.IsReady -and -not $pwdNow.StartsWith($drv.Name, [StringComparison]::OrdinalIgnoreCase)) {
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
      if ($hostName -and $pwdNow.StartsWith($j)) { continue }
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
      $remoteProc = New-Proc $SSH @('-T', '-o', 'ServerAliveInterval=30', '-o', 'LogLevel=ERROR',
                                    '-L', "$($script:PRE_PORT):127.0.0.1:$($script:PRE_PORT)", $hostName, $REMOTE_LOOP) $true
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
$PIN = $false; $UNPIN = $false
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
    '^--pin$'           { $PIN = $true; break }
    '^--unpin$'         { $UNPIN = $true; break }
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
  $b = [Text.Encoding]::UTF8.GetBytes($cmd + "`n")
  $p.StandardInput.BaseStream.Write($b, 0, $b.Length); $p.StandardInput.Close()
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

if ($UNPIN) {
  Remove-Item -LiteralPath $PINNED_FILE -Force -ErrorAction SilentlyContinue
  Ok "Unpinned default workspace (running 'peek' will show the workspace picker)."
  exit 0
}
if ($SETUP) { exit (Setup $SETUP_HOST) }
if (-not (Test-Path -LiteralPath $SERVER)) { Err 'peek_server.py not found next to peek.ps1 - reinstall with install.ps1'; exit 1 }
$interactive = $true
try { $interactive = (-not [Console]::IsInputRedirected) -and (-not [Console]::IsOutputRedirected) } catch {}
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
  if (-not $OPEN) { return }
  try {
    if ($IsMacOS) { & open $u } elseif ($IsLinux) { & xdg-open $u *> $null } else { Start-Process $u }
  } catch {}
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
      $script:P = New-Proc $SSH @('-T', '-o', 'ServerAliveInterval=30', '-o', 'LogLevel=ERROR',
                                  '-L', "${port}:127.0.0.1:${port}", $HOSTNAME_, $REMOTE) $true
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
  if ($script:PRE_SSH) {
    try { if (-not $script:PRE_SSH.HasExited) { $script:PRE_SSH.Kill() } } catch {}
    try { $script:PRE_SSH.StandardInput.Close() } catch {}
  }
  if ($keys) { try { [Console]::TreatControlCAsInput = $false } catch {} }
  if ($enc) { try { [Console]::OutputEncoding = $enc } catch {} }
}
