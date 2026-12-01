# Remove peek on Windows. Python packages it may have installed are left alone.
#   irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.ps1 | iex
& {   # a block of its own, so nothing leaks into your session through iex
  $DIR = $env:PEEK_HOME
  if (-not $DIR) { $DIR = Join-Path $env:LOCALAPPDATA 'peek' }
  $BIN = Join-Path $DIR 'bin'
  $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if ($userPath) {
    $parts = @($userPath -split ';' | Where-Object { $_ -and $_ -ne $BIN })
    [Environment]::SetEnvironmentVariable('Path', $parts -join ';', 'User')
  }
  Remove-Item -LiteralPath $DIR -Recurse -Force -ErrorAction SilentlyContinue
  Write-Host 'peek removed.'
}
