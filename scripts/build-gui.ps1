param(
    [string]$Name = "Jigration"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Join-Path $PSScriptRoot ".."
Push-Location $ProjectRoot
try {
    uv run pyinstaller --noconfirm --clean Jigration.spec -- --name $Name
    if ($LASTEXITCODE -ne 0) {
        throw "GUI build failed with exit code $LASTEXITCODE."
    }
    Write-Host "Build complete: dist\$Name"
} finally {
    Pop-Location
}
