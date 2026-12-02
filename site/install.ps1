# Legato in one step on Windows: install it, then add it to the coding agents on this computer (Claude Code, Codex,
# opencode, Cursor, Claude Desktop). No API key is needed: your coding agent drives the desktop with its own model.
#
#   powershell -ExecutionPolicy ByPass -c "irm https://legato.computer/install.ps1 | iex"
#   $env:LEGATO_MCP = "claude"; irm https://legato.computer/install.ps1 | iex      # only Claude Code (none: no agent)
#
# It uses uv (https://docs.astral.sh/uv/), installing it first if it is missing: uv brings its own Python.
$ErrorActionPreference = "Stop"

$bin = Join-Path $env:USERPROFILE ".local\bin"
$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv -and (Test-Path (Join-Path $bin "uv.exe"))) { $uv = Join-Path $bin "uv.exe" }
if (-not $uv) {
    Write-Host "Installing uv (from astral.sh) ..."
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex" | Out-Null
    $uv = Join-Path $bin "uv.exe"
    if (-not (Test-Path $uv)) { throw "legato install: uv could not be installed: https://docs.astral.sh/uv/getting-started/installation/" }
}

Write-Host "Installing Legato ..."
& $uv tool install --quiet --upgrade legatolabs
if ($LASTEXITCODE -ne 0) { throw "legato install: uv could not install legatolabs" }
$legato = Join-Path (& $uv tool dir --bin) "legato.exe"
& $legato --version

$mcp = if ($env:LEGATO_MCP) { $env:LEGATO_MCP } else { "all" }
$added = $false
if ($mcp -ne "none") {
    & $legato setup --mcp $mcp
    $added = ($LASTEXITCODE -eq 0)
}
if (-not (($env:Path -split ";") -contains (Split-Path $legato))) {
    Write-Host "(legato is in $(Split-Path $legato); open a new terminal to have it on your PATH)"
}
if ($added) {
    Write-Host "To run tasks from a terminal or Python too (legato run), run: legato setup"
} else {
    Write-Host "Legato is installed. To use it from a terminal or Python, run: legato setup"
    Write-Host "With a coding agent installed later: legato setup --mcp claude (or codex, opencode, cursor)"
}
