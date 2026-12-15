# Remove peek & Peek Desktop App shortcuts on Windows.
#   irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/uninstall.ps1 | iex
& {   # a block of its own, so nothing leaks into your session through iex
  $DIR = $env:PEEK_HOME
  if (-not $DIR) { $DIR = Join-Path $env:LOCALAPPDATA 'peek' }
  $BIN = Join-Path $DIR 'bin'
  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if ($userPath) {
    $parts = @($userPath -split ';' | Where-Object { $_ -and $_ -ne $BIN })
    [Environment]::SetEnvironmentVariable('Path', $parts -join ';', 'User')
  }
  foreach ($folderKind in 'Desktop', 'Programs') {
    $fPath = [Environment]::GetFolderPath($folderKind)
    if ($fPath) { Remove-Item -LiteralPath (Join-Path $fPath 'Peek.lnk') -Force -ErrorAction SilentlyContinue }
  }
  Remove-Item -LiteralPath $DIR -Recurse -Force -ErrorAction SilentlyContinue
  Write-Host 'peek removed.'
}
