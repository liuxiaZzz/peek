# Build the x64 Windows shell. The caller supplies core\peek-core.exe separately.
param([Parameter(Mandatory = $true)][string]$OutputDir)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$sdk = '1.0.2903.40'
$nuget = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$sdk/microsoft.web.webview2.$sdk.nupkg"
$stage = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stage)
try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  $zip = Join-Path $stage 'sdk.zip'
  Invoke-WebRequest -UseBasicParsing -Uri $nuget -OutFile $zip
  if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash -ne 'ef128016dd1e51c59178c827ed5b8aa3322c57afa8675d930f8109505542ad74') {
    throw "Unexpected WebView2 SDK package for $sdk"
  }
  Expand-Archive -LiteralPath $zip -DestinationPath "$stage\sdk"
  [void](New-Item -ItemType Directory -Path $OutputDir -Force)
  $dest = (Resolve-Path -LiteralPath $OutputDir).Path
  $notices = Join-Path $dest 'Licenses\WebView2'
  [void](New-Item -ItemType Directory -Path $notices -Force)
  Copy-Item -LiteralPath "$stage\sdk\LICENSE.txt", "$stage\sdk\NOTICE.txt" -Destination $notices
  foreach ($library in 'Core', 'WinForms') {
    Copy-Item -LiteralPath "$stage\sdk\lib\net462\Microsoft.Web.WebView2.$library.dll" -Destination $dest -Force
  }
  Copy-Item -LiteralPath "$stage\sdk\runtimes\win-x64\native\WebView2Loader.dll" -Destination $dest -Force
  $options = @(
    '/nologo', '/target:winexe', '/platform:x64', '/optimize+',
    '/reference:System.dll', '/reference:System.Core.dll', '/reference:System.Drawing.dll', '/reference:System.Windows.Forms.dll',
    "/reference:$dest\Microsoft.Web.WebView2.Core.dll", "/reference:$dest\Microsoft.Web.WebView2.WinForms.dll",
    "/win32icon:$PSScriptRoot\..\..\peek.ico", "/win32manifest:$PSScriptRoot\Peek.manifest",
    "/out:$dest\Peek.exe", "$PSScriptRoot\Peek.cs"
  )
  & $csc @options
  if ($LASTEXITCODE -ne 0) { throw "Peek.exe compilation failed ($LASTEXITCODE)" }
  Write-Host "Built $dest\Peek.exe"
} finally {
  Remove-Item -LiteralPath $stage -Recurse -Force
}
