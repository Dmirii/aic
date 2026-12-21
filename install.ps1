$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$lock = Join-Path $PSScriptRoot 'requirements.lock'

if (-not (Test-Path $python)) {
    throw 'Project venv not found. Create it first with: py -3.12 -m venv .venv'
}
if (-not (Test-Path $lock)) {
    throw 'Reviewed requirements.lock not found. Generate and review a target Windows/Python 3.12 lock before installing dependencies.'
}

& $python -m pip install --disable-pip-version-check -r $lock
if ($LASTEXITCODE -ne 0) {
    throw "Dependency installation failed with exit code $LASTEXITCODE"
}

Write-Host 'Pinned dependencies installed in the project .venv.'
