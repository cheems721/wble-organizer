<#
.SYNOPSIS
    Builds a standalone Windows executable (dist\WBLE Organizer.exe) using PyInstaller.
#>
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    $PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $PyExe)) {
        throw "Virtual environment not found at $PyExe. Run 'Launch WBLE Organizer.bat' or create .venv first."
    }

    & $PyExe -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Installing PyInstaller into .venv..."
        & (Join-Path $RepoRoot ".venv\Scripts\pip.exe") install pyinstaller
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "Building WBLE Organizer.exe..."
    & $PyExe -m PyInstaller `
        --noconfirm `
        --clean `
        --windowed `
        --onefile `
        --name "WBLE Organizer" `
        --add-data "wble_organizer/ui;wble_organizer/ui" `
        --collect-all webview `
        --collect-all clr_loader `
        --collect-all pythonnet `
        "wble_organizer/__main__.py"

    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Host ""
    Write-Host "Build complete: $(Join-Path $RepoRoot 'dist\WBLE Organizer.exe')"
}
finally {
    Pop-Location
}
