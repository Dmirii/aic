$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    throw 'Docker CLI is not installed.'
}
& docker compose --project-name aic-searxng -f docker-compose.yml down
if ($LASTEXITCODE -ne 0) {
    throw 'SearXNG could not be stopped cleanly. Check Docker Desktop.'
}
Write-Host 'SearXNG container stopped. The local .env secret was kept; the project .env was not changed.'
