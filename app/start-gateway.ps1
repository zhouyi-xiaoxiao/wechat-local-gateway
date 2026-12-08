$ErrorActionPreference = 'Stop'
$runtime = if ($env:WECHAT_GATEWAY_HOME) { $env:WECHAT_GATEWAY_HOME } else { Split-Path $PSScriptRoot -Parent }
$pythonw = Join-Path $runtime '.venv\Scripts\pythonw.exe'
$gateway = Join-Path $runtime 'app\gateway.py'
if (-not (Test-Path -LiteralPath $pythonw)) { throw "Missing runtime: $pythonw" }
if (-not (Test-Path -LiteralPath $gateway)) { throw "Missing gateway: $gateway" }
$env:PYTHONUTF8 = '1'
Set-Location (Split-Path -Parent $gateway)
& $pythonw $gateway
