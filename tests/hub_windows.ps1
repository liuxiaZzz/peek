# Run with powershell.exe -NoProfile -File tests/hub_windows.ps1 (or pwsh).
# No real SSH session, keys, pip installs or profile reads.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ('peek-hub-test-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($root)
$scriptFile = Join-Path (Split-Path -Parent $PSScriptRoot) 'peek.ps1'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($scriptFile, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors -join "`n") }
# Load definitions without executing the launcher.
foreach ($statement in $ast.EndBlock.Statements) {
  if ($statement -is [Management.Automation.Language.FunctionDefinitionAst] -or
      ($statement -is [Management.Automation.Language.AssignmentStatementAst] -and
       $statement.Left.Extent.Text -in '$REMOTE_LOOP', '$REMOTE', '$HUB_LS_MK', '$IMG_RX', '$PICK_PY', '$INSTALL_SCRIPT', '$INSTALL_CODE', '$PACKAGES')) {
    . ([scriptblock]::Create($statement.Extent.Text))
  }
}
function Check($condition, $message) {
  if (-not $condition) { throw "Failed: $message" }
}
$original = @{}
foreach ($name in 'USERPROFILE','LOCALAPPDATA','PEEK_SSH_CONFIG','PUBLIC') {
  $original[$name] = [Environment]::GetEnvironmentVariable($name)
}
try {
  $CONF_DIR = Join-Path $root 'Private space'
  [void][IO.Directory]::CreateDirectory($CONF_DIR)
  $env:USERPROFILE = $root
  $env:LOCALAPPDATA = $CONF_DIR
  $env:PEEK_SSH_CONFIG = Join-Path $root 'config'
  $env:PUBLIC = $root
  $windows = [Environment]::OSVersion.Platform -eq 'Win32NT'
  $publicFile = Join-Path $root 'peek-askpass.cmd'
  [IO.File]::WriteAllText($publicFile, 'do not use')
  $helper = Get-AskpassCmd
  $other = Get-AskpassCmd
  Check ($other -ne $helper) 'each attempt gets a fresh helper'
  Check ([IO.File]::ReadAllText($publicFile) -eq 'do not use') 'the public directory is untouched'
  $fakePassword = 'test & | < > ^ % ! " $ ()'
  if ($windows) {
    $acl = Get-Acl -LiteralPath ([IO.Path]::GetDirectoryName($helper))
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $rules = $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])
    Check ($acl.AreAccessRulesProtected -and $rules.Count -eq 1 -and $rules[0].IdentityReference -eq $sid) 'owner-only ACL'
    $cmd = Join-Path ([Environment]::SystemDirectory) 'cmd.exe'
    $proc = New-Proc $cmd @('/d', '/c', $helper) $true @{PEEK_SSH_PASS=$fakePassword}
  } else {
    Check ([int][IO.File]::GetUnixFileMode($helper) -eq 448) 'owner-only helper'
    $proc = New-Proc $helper @() $true @{PEEK_SSH_PASS=$fakePassword}
  }
  Check ($proc.StandardOutput.ReadToEnd().Trim() -ceq $fakePassword) 'special characters are printed literally'
  Check (-not $proc.StartInfo.EnvironmentVariables['PEEK_SSH_PASS']) 'hub process metadata cleared'
  Remove-AskpassCmd $helper
  Remove-AskpassCmd $other
  Check (-not (Test-Path -LiteralPath $helper)) 'helper cleanup'

  $file = Join-Path $root 'sample.tif'
  [IO.File]::WriteAllText($file,'')
  Check ((Hub-LocalResult $root '').dir.n_img -eq 1) 'local listing'
  Check ((Hub-LocalResult (Join-Path $root 'missing') 'nope').code -eq 'ENOENT') 'missing directory'
  Check ((Hub-LocalResult $file '').code -eq 'ENOTDIR') 'file instead of directory'
  Check ((Hub-LocalResult $root '../nope').code -eq 'EINVAL') 'invalid mkdir'
  Check ((Hub-LocalResult $root 'sample.tif').code -eq 'EMKDIR') 'mkdir error'
  $links = Get-StateShares
  Check ($links -is [array] -and $links.Count -eq 0) 'empty share list'
  $first = @{ id='first'; url='https://example.invalid/a'; path='/slides'; created=1 }
  $second = @{ id='second'; url='https://example.invalid/b'; path='/other'; created=2 }
  Update-SharesCache 'lab' @($first)
  $links = Get-StateShares
  Check ($links -is [array] -and $links.Count -eq 1 -and $links[0].id -eq 'first') 'single share remains an array'
  Update-SharesCache 'lab' @($first, $second)
  $links = Get-StateShares
  Check ($links.Count -eq 2 -and $links[0].id -eq 'second') 'newest link first'
  Update-SharesCache 'lab' @()
  $links = Get-StateShares
  Check ($links -is [array] -and $links.Count -eq 0) 'empty array after stopping shares'
  & {
    function Hub-LocalLs { throw [UnauthorizedAccessException]::new() }
    Check ((Hub-LocalResult 'private' '').code -eq 'EACCES') 'access denied'
  }

  $py = Get-Command python,python3 -CommandType Application -ErrorAction SilentlyContinue |
    Where-Object { $_.Source -notmatch '\\Microsoft\\WindowsApps\\' } | Select-Object -First 1
  if ($py) {
    # Subprocess calls are recorded, never executed.
    $stub = @'
import sys, subprocess, sysconfig, os
from pathlib import Path
mode, root = sys.argv[1:3]
os.environ['HOME'] = os.environ['USERPROFILE'] = os.environ['LOCALAPPDATA'] = root
sysconfig.get_path = lambda _: root
sys.prefix = sys.base_prefix if mode != 'venv' else root
def record(argv):
    print('|'.join(argv))
    return 0
subprocess.call = record
'@
    $fixture = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($stub))
    $testCode = "import base64;exec(base64.b64decode('$fixture'));$INSTALL_CODE"
    $plain = & $py.Source -I -B -c $testCode user $root
    Check ($LASTEXITCODE -eq 0 -and ($plain -join ' ') -match '--user') 'standard user install'
    [IO.File]::WriteAllText((Join-Path $root 'EXTERNALLY-MANAGED'),'')
    $managed = & $py.Source -I -B -c $testCode managed $root
    Check ($LASTEXITCODE -eq 0 -and $managed[0].Contains('|-m|venv|') -and $managed[-1] -match 'venv.*python.*\|-m\|pip' -and ($managed -join ' ') -notmatch '--user') 'managed system creates a venv'
    $inside = & $py.Source -I -B -c $testCode venv $root
    Check ($LASTEXITCODE -eq 0 -and ($inside -join ' ') -notmatch '--user|\|-m\|venv') 'existing venv'
  }

  # Exercise Hub SSH argument construction and wire parsing over fake pipes.
  function Free-Port { 41789 }
  function Get-Command { [pscustomobject]@{Source='mock-ssh'} }
  $mockError = ''
  $script:launches = 0
  function New-Proc($exe, $argList, $capture, $extraEnv) {
    $script:launches++
    $script:mockArgs = $argList
    $script:lastHelper = $extraEnv.SSH_ASKPASS
    $data = if ($mockError) { '' } else { "PWD`t/media/slides`nJMP`t/media`nJMP`t/media/slides`nEND`n" }
    $mockProc = [pscustomobject]@{
      StandardInput = [IO.StreamWriter]::new([IO.MemoryStream]::new())
      StandardOutput = [IO.StringReader]::new($data)
      StandardError = [IO.StringReader]::new($mockError)
      HasExited = $true
      ExitCode = if ($mockError) { 255 } else { 0 }
    }
    $mockProc | Add-Member ScriptMethod WaitForExit { return $true }
    return $mockProc
  }
  $request = @{host='amy@node.test'; port='2222'; save_config=$false}
  $reply = Hub-Connect $request
  Check ($reply.ok -and $reply.host -ceq 'amy@node.test#2222') 'custom port retained'
  Check (($reply.dir.jumps -join ' ') -ceq '/media') 'jump to parent mount remains visible'
  Check (($mockArgs -join ' ') -match '-p 2222 amy@node.test ') 'initial ssh port'
  Check ((Hub-OpenSsh $reply.host '').ok -and ($mockArgs -join ' ') -match '-p 2222 amy@node.test ') 'reopen retained port'
  Check ((Hub-Setup $reply.host '').ok -and ($mockArgs -join ' ') -match '-p 2222 amy@node.test ') 'setup retained port'
  Check (((Resolve-SshEndpoint 'amy@node.test#22').argv -join ' ') -ceq '-p 22 amy@node.test') 'explicit port 22'
  Check (((Resolve-SshEndpoint 'lab').argv -join ' ') -ceq 'lab') 'use config port when unspecified'
  $request.save_config = $true; $request.alias = 'lab'
  $reply = Hub-Connect $request
  $saved = [IO.File]::ReadAllText($env:PEEK_SSH_CONFIG)
  Check ($reply.ok -and $reply.host -ceq 'lab' -and $saved -match 'Host lab\s+HostName node.test\s+User amy\s+Port 2222') 'save user@host'
  $previousLaunches = $launches
  $request.host = 'other.test'; $request.user = 'amy'; $request.alias = 'LAB'
  Check ((Hub-Connect $request).code -eq 'ALIAS_CONFLICT') 'case-insensitive alias collision'
  Check ([IO.File]::ReadAllText($env:PEEK_SSH_CONFIG) -ceq $saved) 'conflict preserves config'
  foreach ($bad in @(@{host='other#0'}, @{host='x';port=65536}, @{host='x';port=0},
                      @{host='x#22';port='23'}, @{host='me@lab';user='someone'},
                      @{host='-notahost'}, @{host="lab`nHost other"},
                      @{host='a@b';alias="bad`nalias";save_config=$true})) {
    Check (-not (Hub-Connect $bad).ok) 'reject malformed endpoint'
  }
  Check ($launches -eq $previousLaunches) 'rejected requests never launch ssh'
  [IO.File]::AppendAllText($env:PEEK_SSH_CONFIG, "Host *`n  ServerAliveInterval 45`nInclude first`n")
  [IO.File]::WriteAllText((Join-Path $root 'first'), "Include second`n")
  $included = Join-Path $root 'second'
  [IO.File]::WriteAllText($included, "Include first`nHost=Test1 Test2`n  User amy`n")
  $request.alias = 'test2'
  Check ((Hub-Connect $request).code -eq 'ALIAS_CONFLICT') 'nested Include and multi-alias host'
  $request.alias = 'lab-2'
  foreach ($directive in 'HostName wrong.test','User Amy','Port 22') {
    [IO.File]::WriteAllText($included, "Host lab-*`n  $directive`n")
    Check ((Hub-Connect $request).code -eq 'ALIAS_CONFLICT') "wildcard conflict ($directive)"
  }
  [IO.File]::WriteAllText($included, "Host * !lab-?`n  Port 22`nHost lab-*`n  User amy`n  Port 2222`n")
  Check ((Hub-Connect $request).host -eq 'lab-2') 'negative patterns and matching settings are allowed'
  Check ($mockArgs -contains '-F' -and $mockArgs -contains $env:PEEK_SSH_CONFIG) 'configured file passed to ssh'
  [IO.File]::WriteAllText($included, "Host *`n  ForwardAgent no`n")
  $request.alias = 'x'
  Check ((Hub-Connect $request).host -eq 'amy@x') 'one-letter alias cannot be mistaken for a drive'
  $mockError = 'Permission denied (publickey).'
  $reply = Hub-OpenSsh 'lab' ''
  Check (-not $reply.need_password -and $reply.code -eq 'KEY_ONLY') 'key-only connection'
  $reply = Hub-Setup 'lab' ''
  Check (-not $reply.need_password -and $reply.code -eq 'KEY_ONLY') 'key-only setup'
  $mockError = 'Permission denied (publickey,keyboard-interactive).'
  Check ((Hub-OpenSsh 'lab' '').need_password) 'interactive login offered'
  $mockError = 'Permission denied (publickey,password).'
  Check ((Hub-Setup 'lab' 'mock').need_password) 'password setup'
  Check ($lastHelper -and -not (Test-Path -LiteralPath $lastHelper)) 'helper deleted on failed setup'
  Check (-not (Get-HubSshError 'lab' 'Permission denied reading config').need_password) 'no prompt on filesystem error'
  Write-Host 'PowerShell hub regression tests passed'
} finally {
  foreach ($name in $original.Keys) { [Environment]::SetEnvironmentVariable($name, $original[$name]) }
  [IO.Directory]::Delete($root, $true)
}
