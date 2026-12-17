# Remove Peek and its shortcuts, keeping unrelated applications and files.
& {
  $ErrorActionPreference = 'Stop'
  $dir = if ($env:PEEK_HOME) { $env:PEEK_HOME } else { Join-Path $env:LOCALAPPDATA 'peek' }
  $bin = Join-Path $dir 'bin'
  $launcher = Join-Path $dir 'peek.ps1'
  if (-not (Test-Path -LiteralPath $launcher) -or -not [IO.File]::ReadAllText($launcher).Contains('github.com/liuxiaZzz/peek')) {
    Write-Warning "No Peek installation found at $dir."
    return
  }
  if (-not $env:PEEK_NO_DESKTOP) {
    $wsh = New-Object -ComObject WScript.Shell
    foreach ($kind in 'Desktop', 'Programs') {
      $folder = [Environment]::GetFolderPath($kind)
      if (-not $folder) { continue }
      foreach ($name in 'Peek Web.lnk', 'Peek Web Viewer.lnk', 'Peek.lnk', 'Peek Viewer.lnk') {
        $path = Join-Path $folder $name
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $link = $wsh.CreateShortcut($path)
        $old = ($link.TargetPath -eq (Join-Path $env:SystemRoot 'System32\wscript.exe')) -and ($link.Arguments.Trim('"') -eq (Join-Path $dir 'Peek.vbs'))
        $ours = ($link.TargetPath -eq (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe')) -and $link.Arguments.EndsWith("`"$launcher`" --app --desktop")
        if ($old -or $ours -or $link.TargetPath -eq (Join-Path $dir 'PeekWeb.exe')) { Remove-Item -LiteralPath $path -Force }
      }
    }
  }
  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if (($userPath -split ';') -contains $bin) {
    $parts = @($userPath -split ';' | Where-Object { $_ -and $_ -ne $bin })
    [Environment]::SetEnvironmentVariable('Path', $parts -join ';', 'User')
  }
  foreach ($f in 'peek.ps1', 'peek_hub.html', 'peek_server.py', 'peek.ico', 'Peek.vbs', 'PeekWeb.exe', 'bin\peek.cmd') {
    $path = Join-Path $dir $f
    if (Test-Path -LiteralPath $path -PathType Leaf) { Remove-Item -LiteralPath $path -Force }
  }
  foreach ($d in $bin, $dir) {
    if ((Test-Path -LiteralPath $d) -and -not (Get-ChildItem -LiteralPath $d -Force)) { [IO.Directory]::Delete($d) }
  }
  Write-Host 'peek removed.'
}
