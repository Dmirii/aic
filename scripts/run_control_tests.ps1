# Прогон всех 30 контрольных заданий Айка одной командой.
# Запускать из папки проекта при запущенном run.ps1 (127.0.0.1:8000).
# Результат: control-runs\<время>\results.md и scores.csv
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw 'Нет .venv. Сначала установите проект по README.md.' }
& $python (Join-Path $root 'scripts\control_run.py') --all
