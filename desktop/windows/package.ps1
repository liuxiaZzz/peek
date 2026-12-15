# Package the native shell and the bundled service as a per-user Windows install.
param(
  [Parameter(Mandatory = $true)][string]$InputDir,
  [Parameter(Mandatory = $true)][string]$OutputDir
)
$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath $InputDir).Path
foreach ($file in 'Peek.exe', 'core\peek-core.exe', 'WebView2Loader.dll',
    'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll',
    'Licenses\WebView2\LICENSE.txt', 'Licenses\WebView2\NOTICE.txt') {
  if (-not (Test-Path -LiteralPath (Join-Path $source $file) -PathType Leaf)) {
    throw "Missing $file in $source"
  }
}
[void](New-Item -ItemType Directory -Path $OutputDir -Force)
$dest = (Resolve-Path -LiteralPath $OutputDir).Path
if ($dest -eq $source -or $dest.StartsWith("$source\", [StringComparison]::OrdinalIgnoreCase)) {
  throw 'The installer output must be outside the application folder.'
}
$iscc = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'Inno Setup 6\ISCC.exe'
if (-not (Test-Path -LiteralPath $iscc)) {
  $iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
  if (-not $iscc) { throw 'Inno Setup 6 is required to package Peek.' }
}
& $iscc /Qp "/DAppSource=$source" "/O$dest" "$PSScriptRoot\Peek.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed ($LASTEXITCODE)" }
Write-Host "Built $dest\Peek-Windows-x64.exe"
