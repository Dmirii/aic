# Run all 30 control tasks of AIC in one command.
# Start run.ps1 first (API on 127.0.0.1:8000). Results: control-runs\<time>\results.md
# This file is ASCII-only on purpose: Windows PowerShell 5 misreads UTF-8 without BOM.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw 'No .venv folder. Install the project first (see README.md).' }
& $python (Join-Path $root 'scripts\control_run.py') --all
