# Creates the `asw` command: two small shims in npm's global folder, which is already on PATH
# when Codex CLI is installed with npm. Run again if you move this folder.
$ErrorActionPreference = 'Stop'

$bin = Join-Path $env:APPDATA 'npm'
$script = Join-Path $PSScriptRoot 'agent_switcher.py'
New-Item -ItemType Directory -Force $bin | Out-Null

$quoted = $script.Replace("'", "''")
Set-Content (Join-Path $bin 'asw.ps1') "& python '$quoted' @args`nexit `$LASTEXITCODE"
Set-Content (Join-Path $bin 'asw.cmd') "@echo off`r`npython `"$script`" %*"

Write-Host "Installed asw to $bin"
if (($env:PATH -split ';') -notcontains $bin) {
  Write-Warning "$bin is not on PATH. Add it, then open a new terminal."
}
