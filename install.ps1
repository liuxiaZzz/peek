# Install peek + Peek Desktop App on Windows into your user folder (no administrator needed).
#   irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.ps1 | iex
#   or from a clone: powershell -ExecutionPolicy Bypass -File peek\install.ps1
& {   # a block of its own, so nothing leaks into your session through iex
  $ErrorActionPreference = 'Stop'
  try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
  $branch = if ($env:PEEK_BRANCH) { $env:PEEK_BRANCH } else { 'v2' }
  $ref = $branch
  try {
    $s = Invoke-RestMethod -UseBasicParsing -Headers @{ 'User-Agent' = 'peek-installer'; 'Accept' = 'application/vnd.github.sha' } -Uri "https://api.github.com/repos/liuxiaZzz/peek/commits/$branch" -TimeoutSec 5
    if ("$s".Trim() -match '^[0-9a-f]{40}$') { $ref = "$s".Trim() }
  } catch {}
  $RAW = "https://raw.githubusercontent.com/liuxiaZzz/peek/$ref"
  $DIR = $env:PEEK_HOME
  if (-not $DIR) { $DIR = Join-Path $env:LOCALAPPDATA 'peek' }
  $BIN = Join-Path $DIR 'bin'
  New-Item -ItemType Directory -Force -Path $BIN | Out-Null

  $here = $PSScriptRoot    # empty when run through "irm ... | iex"
  foreach ($f in 'peek.ps1', 'peek_server.py', 'peek_hub.html', 'peek.ico') {
    $dst = Join-Path $DIR $f
    if ($here -and (Test-Path -LiteralPath (Join-Path $here $f))) { Copy-Item -LiteralPath (Join-Path $here $f) -Destination $dst -Force }
    else { Invoke-WebRequest -UseBasicParsing -Uri "$RAW/$f" -OutFile $dst }
  }

  # Windowless GUI launcher (.vbs run via wscript.exe = zero console flash when double-clicked!)
  $vbs = "Set sh = CreateObject(`"WScript.Shell`")`r`n" +
         "d = CreateObject(`"Scripting.FileSystemObject`").GetParentFolderName(WScript.ScriptFullName)`r`n" +
         "sh.Run `"powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"`"`" & d & `"\peek.ps1`"`" --app`", 0, False`r`n"
  $vbsPath = Join-Path $DIR 'Peek.vbs'
  [IO.File]::WriteAllText($vbsPath, $vbs, (New-Object Text.ASCIIEncoding))

  # CLI shim on PATH ("peek" in PowerShell / cmd)
  $cmd = "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0..\peek.ps1`" %*`r`nexit /b %errorlevel%`r`n"
  [IO.File]::WriteAllText((Join-Path $BIN 'peek.cmd'), $cmd, (New-Object Text.ASCIIEncoding))

  # Create Desktop & Start Menu App Shortcuts with Peek's icon
  $icoPath = Join-Path $DIR 'peek.ico'
  $wscriptExe = Join-Path $env:SystemRoot 'System32\wscript.exe'
  if (-not $env:PEEK_NO_DESKTOP) {
    try {
      $wsh = New-Object -ComObject WScript.Shell
      foreach ($folderKind in 'Desktop', 'Programs') {
        $fPath = [Environment]::GetFolderPath($folderKind)
        if ($fPath -and (Test-Path -LiteralPath $fPath)) {
          $lnk = $wsh.CreateShortcut((Join-Path $fPath 'Peek.lnk'))
          $lnk.TargetPath = $wscriptExe
          $lnk.Arguments = "`"$vbsPath`""
          $lnk.WorkingDirectory = $HOME
          if (Test-Path -LiteralPath $icoPath) { $lnk.IconLocation = "$icoPath,0" }
          $lnk.Description = 'Peek - Whole-Slide Pathology Viewer & Annotator'
          $lnk.Save()
        }
      }
    } catch {}
  }

  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  $parts = @(); if ($userPath) { $parts = $userPath -split ';' | Where-Object { $_ } }
  if ($parts -notcontains $BIN) {
    [Environment]::SetEnvironmentVariable('Path', (@($parts) + $BIN) -join ';', 'User')
    $added = $true
  }
  if (($env:Path -split ';') -notcontains $BIN) { $env:Path = "$env:Path;$BIN" }

  Write-Host ([string][char]0x2713 + ' Peek Desktop App installed (Desktop & Start Menu icon created!)') -ForegroundColor Magenta
  if ($added) { Write-Host "  Added $BIN to your PATH." }
  if (-not (Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue)) {
    Write-Host '  ssh is missing: Settings > System > Optional features > Add a feature > "OpenSSH Client".' -ForegroundColor Yellow
  }
  Write-Host '  Next time, just double-click the "Peek" icon on your Desktop or Start Menu!'

  if (-not $env:PEEK_NO_LAUNCH -and (Test-Path -LiteralPath $wscriptExe)) {
    try { Start-Process -FilePath $wscriptExe -ArgumentList @("`"$vbsPath`"") | Out-Null } catch {}
  }
}
