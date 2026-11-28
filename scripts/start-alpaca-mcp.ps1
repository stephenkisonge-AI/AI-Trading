# Launches the Alpaca MCP server with credentials loaded from the project-local .env file.
# Registered with Claude Code so API keys live only in .env, never in Claude Code's config.
#
# Fast path: a PERSISTENT uv tool install of the pinned version, started
# directly — nothing is resolved or installed at launch.
#   One-time setup:  uv tool install alpaca-mcp-server==2.4.1
# Fallback: uvx with the same pin. uvx keeps its environment only in a
# disposable cache, so a cold start can re-resolve against PyPI and reinstall
# all ~69 packages first; on 2026-11-28 that pushed startup past Claude Code's
# 30s MCP connect timeout ("Installed 69 packages" in the MCP log) even with
# the version pinned. Bump the pin deliberately, in BOTH places below.

$ErrorActionPreference = 'Stop'

$Pin = '==2.4.1'

# FastMCP's startup banner runs a PyPI "update available" check (up to ~2s
# per HTTP phase, often more) before the server answers `initialize`.
# Measured 2026-11-28: ~22s to initialize with it, 11-16s without.
$env:FASTMCP_CHECK_FOR_UPDATES = 'off'
$env:FASTMCP_SHOW_SERVER_BANNER = 'false'

$envPath = Join-Path $PSScriptRoot '..\.env' | Resolve-Path

if (-not (Test-Path $envPath)) {
    Write-Error ".env not found at $envPath"
    exit 1
}

# Use the persistent install only if it is the pinned version: another
# machine may hold an older install under the same exe name (v1.0.x needs a
# `serve` subcommand and has no --env-file flag).
$exe = Join-Path $env:USERPROFILE '.local\bin\alpaca-mcp-server.exe'
$receipt = Join-Path $env:APPDATA 'uv\tools\alpaca-mcp-server\uv-receipt.toml'
$pinnedInstall = (Test-Path $exe) -and (Test-Path $receipt) -and
    ((Get-Content $receipt -Raw) -match [regex]::Escape("specifier = `"$Pin`""))

if ($pinnedInstall) {
    & $exe --env-file "$envPath"
} else {
    [Console]::Error.WriteLine("start-alpaca-mcp: no persistent alpaca-mcp-server$Pin install; " +
        "falling back to uvx (slow cold start). Fix: uv tool install alpaca-mcp-server$Pin")
    & "$env:USERPROFILE\.local\bin\uvx.exe" --from "alpaca-mcp-server$Pin" alpaca-mcp-server --env-file "$envPath"
}
