# Install Peek Web and its CLI on Windows without administrator rights.
#   irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.ps1 | iex
#   or from a clone: powershell -ExecutionPolicy Bypass -File peek\install.ps1
& {
  $ErrorActionPreference = 'Stop'
  $branch = if ($env:PEEK_BRANCH) { $env:PEEK_BRANCH } else { 'main' }
  $dir = if ($env:PEEK_HOME) { $env:PEEK_HOME } else { Join-Path $env:LOCALAPPDATA 'peek' }
  $bin = Join-Path $dir 'bin'
  $exe = Join-Path $dir 'PeekWeb.exe'
  $files = @('peek.ps1', 'peek_server.py', 'peek_hub.html', 'peek.ico')
  $here = $PSScriptRoot
  $local = $here -and (Test-Path -LiteralPath (Join-Path $here 'peek.ps1'))
  $stage = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $stage | Out-Null
  try {
    # Fetch a single revision before updating an existing installation.
    if (-not $local) {
      [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
      $ref = $branch
      $nonce = [DateTime]::UtcNow.Ticks
      try {
        $s = Invoke-RestMethod -UseBasicParsing -Headers @{ 'User-Agent' = 'peek-installer'; 'Accept' = 'application/vnd.github.sha' } -Uri "https://api.github.com/repos/liuxiaZzz/peek/commits/${branch}?peek=$nonce" -TimeoutSec 8
        if ("$s".Trim() -match '^[0-9a-f]{40}$') { $ref = "$s".Trim() }
      } catch { Write-Verbose 'Cannot resolve the branch. Checking the downloaded files for matching versions.' }
    }
    foreach ($f in $files) {
      $dst = Join-Path $stage $f
      if ($local) { Copy-Item -LiteralPath (Join-Path $here $f) -Destination $dst }
      else { Invoke-WebRequest -UseBasicParsing -Uri "https://raw.githubusercontent.com/liuxiaZzz/peek/$ref/${f}?peek=$nonce" -OutFile $dst }
    }
    $launcher = [IO.File]::ReadAllText((Join-Path $stage 'peek.ps1'))
    $server = [IO.File]::ReadAllText((Join-Path $stage 'peek_server.py'))
    $hub = [IO.File]::ReadAllText((Join-Path $stage 'peek_hub.html'))
    $version = [regex]::Match($launcher, '(?m)^\$VERSION = ''([0-9.]+)''').Groups[1].Value
    if (-not $version -or -not $server.Contains(('VERSION = "{0}"' -f $version)) -or -not $hub.Contains('__PEEK_TOKEN__')) {
      throw "Incomplete or mismatched Peek release. Retry the install or use a fresh clone of $branch."
    }
    if (-not $env:PEEK_NO_DESKTOP -or -not $env:PEEK_NO_LAUNCH) {
      # PowerShell's -WindowStyle Hidden runs too late to prevent a console
      # from opening. Start the script without one from a GUI executable.
      $source = @'
using System;
using System.Diagnostics;
using System.IO;

static class PeekWeb {
    static void Main() {
        string shell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        string script = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "peek.ps1");
        Process.Start(new ProcessStartInfo(shell, "-NoProfile -ExecutionPolicy Bypass -File \"" + script + "\" --app --desktop") {
            UseShellExecute = false, CreateNoWindow = true
        });
    }
}
'@
      $csc = Join-Path $env:SystemRoot 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
      $src = Join-Path $stage 'PeekWeb.cs'
      [IO.File]::WriteAllText($src, $source, [Text.Encoding]::ASCII)
      & $csc /nologo /target:winexe /optimize+ "/out:$stage\PeekWeb.exe" $src
      if ($LASTEXITCODE -ne 0) { throw 'Cannot build the Peek Web launcher.' }
      $files += 'PeekWeb.exe'
    }
    [void][IO.Directory]::CreateDirectory($bin)
    foreach ($f in $files) { Copy-Item -LiteralPath (Join-Path $stage $f) -Destination (Join-Path $dir $f) -Force }
  } finally { Remove-Item -LiteralPath $stage -Recurse -Force }

  $cmd = "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0..\peek.ps1`" %*`r`nexit /b %errorlevel%`r`n"
  [IO.File]::WriteAllText((Join-Path $bin 'peek.cmd'), $cmd, [Text.Encoding]::ASCII)

  if (-not $env:PEEK_NO_DESKTOP) {
    $oldShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $scriptPath = Join-Path $dir 'peek.ps1'
    $oldArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`" --app --desktop"
    $wsh = New-Object -ComObject WScript.Shell
    foreach ($kind in 'Desktop', 'Programs') {
      $folder = [Environment]::GetFolderPath($kind, 'Create')
      if (-not $folder) { Write-Warning "Cannot locate $kind. Run peek to open Peek Web."; continue }
      $created = $false
      foreach ($name in 'Peek Web.lnk', 'Peek Web Viewer.lnk') {
        $path = Join-Path $folder $name
        $link = $wsh.CreateShortcut($path)
        if (Test-Path -LiteralPath $path) {
          $old = ($link.TargetPath -eq (Join-Path $env:SystemRoot 'System32\wscript.exe')) -and ($link.Arguments.Trim('"') -eq (Join-Path $dir 'Peek.vbs'))
          $legacy = $link.TargetPath -eq $oldShell -and $link.Arguments -eq $oldArgs
          if (-not $old -and -not $legacy -and $link.TargetPath -ne $exe) { continue }
        }
        $link.TargetPath = $exe
        $link.Arguments = ''
        $link.WorkingDirectory = $HOME
        $link.IconLocation = (Join-Path $dir 'peek.ico') + ',0'
        $link.Description = 'Peek Web - Whole-Slide Pathology Viewer & Annotator'
        $link.Save()
        Write-Host "Created $path"
        $created = $true
        break
      }
      if (-not $created) { Write-Warning "Keeping existing shortcuts in $folder. Run peek to open Peek Web." }
    }
  }

  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  $parts = @($userPath -split ';' | Where-Object { $_ })
  if ($parts -notcontains $bin -and -not ($env:PEEK_HOME -and $env:PEEK_NO_DESKTOP)) {
    [Environment]::SetEnvironmentVariable('Path', (@($parts) + $bin) -join ';', 'User')
    Write-Host "Added $bin to your PATH."
  }
  if (($env:Path -split ';') -notcontains $bin) { $env:Path = "$env:Path;$bin" }
  Write-Host "Peek Web (browser launcher) and CLI $version installed at $dir"
  if (-not (Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue)) {
    Write-Host 'For remote folders, install the OpenSSH Client in Windows Optional Features.' -ForegroundColor Yellow
  }
  if (-not $env:PEEK_NO_LAUNCH) { Start-Process -FilePath $exe }
}
