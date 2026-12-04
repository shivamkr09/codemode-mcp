<#
.SYNOPSIS
  Build the documentation and deploy it to Vercel.

.EXAMPLE
  ./scripts/deploy-docs.ps1                 # production deploy to the "codemode-mcp" project (asks you to log in once)
  ./scripts/deploy-docs.ps1 -Project my-docs
  ./scripts/deploy-docs.ps1 -Temporary      # no account needed: temporary deployment you can claim later
#>
param(
    [string]$Project = "codemode-mcp",
    [switch]$Temporary
)
$ErrorActionPreference = "Stop"
# Tools installed per-user (uv, node) may not be on PATH in shells opened before installation.
$env:Path = "$env:Path;" + [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "Building docs..." -ForegroundColor Cyan
$env:NO_MKDOCS_2_WARNING = "1"
uv run --group docs mkdocs build --strict
if ($LASTEXITCODE -ne 0) { throw "mkdocs build failed" }

# Stage the static site in its own folder so Vercel deploys plain files (no remote build).
$stage = Join-Path $root "build\vercel-docs"
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory $stage | Out-Null
Copy-Item -Path (Join-Path $root "site\*") -Destination $stage -Recurse
'{"trailingSlash": true}' | Set-Content -Path (Join-Path $stage "vercel.json") -Encoding ascii

$vercel = @("--yes", "vercel@latest")
if ($Temporary) {
    Write-Host "Creating a temporary deployment (claim it later from the link Vercel prints)..." -ForegroundColor Cyan
    & npx.cmd @vercel deploy $stage --temporary --yes
} else {
    & npx.cmd @vercel whoami *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Log in to Vercel (a browser window opens):" -ForegroundColor Cyan
        & npx.cmd @vercel login
        if ($LASTEXITCODE -ne 0) { throw "vercel login failed" }
    }
    $who = (& npx.cmd @vercel whoami 2>$null | Select-Object -Last 1)
    Write-Host "Deploying to project '$Project' (production) as Vercel user '$who'." -ForegroundColor Cyan
    Write-Host "  (Wrong account? Run: npx.cmd vercel logout; then rerun this script.)"
    & npx.cmd @vercel deploy $stage --prod --yes --project $Project --create-if-missing
}
if ($LASTEXITCODE -ne 0) { throw "vercel deploy failed" }
