# Install peek on Windows into your user folder (no administrator needed). In PowerShell:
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
  foreach ($f in 'peek.ps1', 'peek_server.py') {
    $dst = Join-Path $DIR $f
    if ($here -and (Test-Path -LiteralPath (Join-Path $here $f))) { Copy-Item -LiteralPath (Join-Path $here $f) -Destination $dst -Force }
    else { Invoke-WebRequest -UseBasicParsing -Uri "$RAW/$f" -OutFile $dst }
  }

  # "peek" on the PATH is a small .cmd that runs peek.ps1, so it works in PowerShell and cmd
  # whatever the script execution policy is. peek.ps1 itself stays off the PATH on purpose:
  # PowerShell would pick it over the .cmd and then refuse to run it.
  $cmd = "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0..\peek.ps1`" %*`r`nexit /b %errorlevel%`r`n"
  [IO.File]::WriteAllText((Join-Path $BIN 'peek.cmd'), $cmd, (New-Object Text.ASCIIEncoding))

  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  $parts = @(); if ($userPath) { $parts = $userPath -split ';' | Where-Object { $_ } }
  if ($parts -notcontains $BIN) {
    [Environment]::SetEnvironmentVariable('Path', (@($parts) + $BIN) -join ';', 'User')
    $added = $true
  }
  if (($env:Path -split ';') -notcontains $BIN) { $env:Path = "$env:Path;$BIN" }

  Write-Host ([string][char]0x2713 + ' peek installed: ' + (Join-Path $BIN 'peek.cmd')) -ForegroundColor Magenta
  if ($added) { Write-Host "  Added $BIN to your PATH (new windows pick it up)." }
  if (-not (Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue)) {
    Write-Host '  ssh is missing: Settings > System > Optional features > Add a feature > "OpenSSH Client".' -ForegroundColor Yellow
  }
  Write-Host '  Try:  peek          (interactive launcher)'
  Write-Host '  Or:   peek yourserver:/path/to/slides -a /path/to/annotations'
}
