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

# A pipx copy (`pipx install asw`) and these shims are two installs of the same tool.
if ((Get-Command pipx -ErrorAction SilentlyContinue) -and ((pipx list --short 2>$null) -match '^asw\s')) {
  Write-Warning "asw is also installed with pipx. Run 'pipx uninstall asw' to use this copy only."
}
$first = Get-Command asw -ErrorAction SilentlyContinue | Select-Object -First 1
if ($first -and -not $first.Source.StartsWith($bin, [StringComparison]::OrdinalIgnoreCase)) {
  Write-Warning "'asw' currently resolves to $($first.Source), which comes before $bin on PATH."
}
if (($env:PATH -split ';') -notcontains $bin) {
  Write-Warning "$bin is not on PATH. Add it, then open a new terminal."
}
