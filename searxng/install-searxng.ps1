$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    throw 'Docker CLI is not installed. Install Docker Desktop yourself from https://www.docker.com/products/docker-desktop/ and rerun this script. This script does not install system software.'
}

& docker info *> $null
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Desktop is installed but its engine is not running. Start Docker Desktop, wait for it to become ready, then rerun this script.'
}

$envFile = Join-Path $PSScriptRoot '.env'
$existing = if (Test-Path -LiteralPath $envFile) { Get-Content -LiteralPath $envFile -Raw } else { '' }
$secretMatch = [regex]::Match($existing, '(?m)^SEARXNG_SECRET=(?<value>[^\r\n]+)\s*$')
if (-not $secretMatch.Success -or [string]::IsNullOrWhiteSpace($secretMatch.Groups['value'].Value)) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    $secret = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    $line = "SEARXNG_SECRET=$secret"
    $preservedLines = @(
        $existing -split '\r?\n' | Where-Object { $_ -notmatch '^\s*SEARXNG_SECRET\s*=' }
    )
    $localEnvironment = (@($preservedLines | Where-Object { -not [string]::IsNullOrEmpty($_) }) + $line) -join [Environment]::NewLine
    Set-Content -LiteralPath $envFile -Value $localEnvironment -Encoding ASCII
}

Write-Host 'Pulling the official SearXNG container and starting it on 127.0.0.1:8888 only.'
& docker compose --project-name aic-searxng -f docker-compose.yml pull
if ($LASTEXITCODE -ne 0) {
    throw 'The SearXNG image could not be pulled. Check Docker Desktop and network access; no AIC search provider was enabled.'
}
& docker compose --project-name aic-searxng -f docker-compose.yml up -d
if ($LASTEXITCODE -ne 0) {
    throw 'SearXNG did not start. Check Docker Desktop and the local compose configuration; no AIC search provider was enabled.'
}

$ready = $false
for ($attempt = 0; $attempt -lt 30 -and -not $ready; $attempt++) {
    try {
        $response = Invoke-WebRequest -Uri 'http://127.0.0.1:8888/' -Method Get -UseBasicParsing -TimeoutSec 2
        $ready = ($response.StatusCode -eq 200)
    } catch {
        $ready = $false
    }
    if (-not $ready) {
        Start-Sleep -Seconds 1
    }
}
if (-not $ready) {
    throw 'SearXNG did not become ready at http://127.0.0.1:8888/. Check Docker Desktop logs with: docker compose --project-name aic-searxng -f docker-compose.yml logs --tail 80'
}

Write-Host 'SearXNG is responding locally at http://127.0.0.1:8888/.'
Write-Host 'AIC remains search-disabled until AIC_SEARCH_PROVIDER=searxng is added to the project .env and AIC is restarted.'
Write-Host 'The configured upstream allowlist is Google, Google Images, Bing Images and DuckDuckGo. No public SearXNG instance or paid AIC search API is configured.'
