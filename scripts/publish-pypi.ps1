<#
.SYNOPSIS
  Test, build, validate and publish codemode-mcp to TestPyPI or PyPI.

.DESCRIPTION
  Prompts for an API token (input hidden; never written to disk or history).
  Create tokens at https://test.pypi.org/manage/account/token/ and https://pypi.org/manage/account/token/
  (for a brand-new project choose scope "Entire account"; after the first upload you can
  replace it with a project-scoped token).

.EXAMPLE
  ./scripts/publish-pypi.ps1 -Target testpypi   # rehearse on TestPyPI first
  ./scripts/publish-pypi.ps1 -Target pypi       # the real thing
#>
param(
    [ValidateSet("testpypi", "pypi")]
    [string]$Target = "testpypi",
    [switch]$SkipTests
)
$ErrorActionPreference = "Stop"
# Tools installed per-user (uv, node) may not be on PATH in shells opened before installation.
$env:Path = "$env:Path;" + [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $SkipTests) {
    Write-Host "Running lint and tests..." -ForegroundColor Cyan
    uv run ruff check .; if ($LASTEXITCODE -ne 0) { throw "ruff failed" }
    uv run pytest -q; if ($LASTEXITCODE -ne 0) { throw "tests failed" }
}

Write-Host "Building..." -ForegroundColor Cyan
if (Test-Path dist) { Remove-Item dist -Recurse -Force }
uv build; if ($LASTEXITCODE -ne 0) { throw "build failed" }
uvx twine check --strict dist/*; if ($LASTEXITCODE -ne 0) { throw "twine check failed" }

$secure = Read-Host "Paste your $Target API token (starts with pypi-; input hidden)" -AsSecureString
$token = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
if (-not $token.StartsWith("pypi-")) { throw "That doesn't look like a PyPI API token" }

$env:UV_PUBLISH_TOKEN = $token
try {
    if ($Target -eq "testpypi") { uv publish --index testpypi } else { uv publish }
    if ($LASTEXITCODE -ne 0) { throw "upload failed" }
} finally {
    Remove-Item Env:UV_PUBLISH_TOKEN -ErrorAction SilentlyContinue
    $token = $null
}

$version = (Select-String -Path pyproject.toml -Pattern '^version = "(.+)"').Matches[0].Groups[1].Value
if ($Target -eq "testpypi") {
    Write-Host "`nPublished to https://test.pypi.org/project/codemode-mcp/$version/" -ForegroundColor Green
    Write-Host "Try it:  pip install -i https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ codemode-mcp==$version"
} else {
    Write-Host "`nPublished to https://pypi.org/project/codemode-mcp/$version/" -ForegroundColor Green
    Write-Host "Try it:  pip install codemode-mcp==$version"
}
