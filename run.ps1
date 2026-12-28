param(
    [switch]$DiagnoseMailru,
    [switch]$DiagnoseYandex,
    [switch]$DiagnoseVoice
)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$envFile = Join-Path $PSScriptRoot '.env'
$allowedEnvNames = @(
    'OLLAMA_BASE_URL', 'OLLAMA_MODEL', 'OLLAMA_NUM_CTX', 'OLLAMA_NUM_PREDICT', 'OLLAMA_KEEP_ALIVE',
    'OLLAMA_TIMEOUT_SECONDS', 'ASSISTANT_MAX_INPUT_CHARS', 'ASSISTANT_HISTORY_MESSAGES',
    'ASSISTANT_HISTORY_CHAR_BUDGET', 'ASSISTANT_MEMORY_CONTEXT_CHAR_BUDGET', 'ASSISTANT_DB_PATH',
    'AIC_SEARCH_PROVIDER', 'AIC_SEARXNG_BASE_URL', 'AIC_SEARCH_MAX_RESULTS', 'AIC_SEARCH_MAX_PAGES',
    'AIC_SEARCH_MAX_REQUESTS_PER_DAY', 'AIC_SEARCH_TIMEOUT_SECONDS',
    'AIC_ASSISTANT_NAME', 'AIC_IMAGE_DAILY_LIMIT', 'AIC_IMAGE_PER_COMMAND', 'AIC_GAP_PROPOSAL_DAILY_LIMIT', 'AIC_TELEGRAM_BOT_TOKEN', 'AIC_TELEGRAM_ALLOWED_USER_IDS', 'AIC_TELEGRAM_OWNER_USER_IDS', 'AIC_TELEGRAM_VOICE_REPLIES_ENABLED', 'AIC_TELEGRAM_STARTUP_NOTICE', 'AIC_TELEGRAM_SELF_SEND_ENABLED', 'AIC_TTS_ENGINE', 'AIC_PIPER_BIN', 'AIC_PIPER_VOICE', 'AIC_TELEGRAM_WEB_SEARCH_ENABLED', 'AIC_MAILRU_ADDRESS',
    'AIC_MAILRU_APP_PASSWORD', 'AIC_MAILRU_ALLOWED_SENDERS', 'AIC_MAILRU_ALLOWED_RECIPIENTS',
    'AIC_MAILRU_MAX_AUTOMATED_EMAILS_PER_DAY', 'AIC_MAILRU_COMMANDS_ENABLED', 'AIC_MAILRU_AUTHSERV_ID', 'AIC_MAILRU_OWNER_ADDRESSES',
    'AIC_YANDEX_MAIL_ENABLED', 'AIC_YANDEX_MAIL_ADDRESS', 'AIC_YANDEX_MAIL_APP_PASSWORD', 'AIC_YANDEX_MAIL_IMAP_HOST',
    'AIC_YANDEX_DISK_ENABLED', 'AIC_YANDEX_DISK_LOGIN', 'AIC_YANDEX_DISK_APP_PASSWORD',
    'AIC_REMOTE_MAX_MESSAGES_PER_MINUTE'
)
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        $entry = $line.Trim()
        if ($entry.Length -eq 0 -or $entry.StartsWith('#')) {
            continue
        }
        if ($entry -notmatch '^(?<name>[A-Za-z_][A-Za-z0-9_]*)=(?<value>.*)$') {
            throw 'The local .env file contains a malformed entry; no value was displayed.'
        }
        $name = $Matches['name']
        if ($allowedEnvNames -notcontains $name) {
            throw 'The local .env file contains an unsupported variable name; no value was displayed.'
        }
        $value = $Matches['value']
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            if ($value.Length -lt 2) {
                throw 'The local .env file contains a malformed quoted value; no value was displayed.'
            }
            $value = $value.Substring(1, $value.Length - 2)
        } elseif ($value.StartsWith('"') -or $value.StartsWith("'") -or $value.EndsWith('"') -or $value.EndsWith("'")) {
            throw 'The local .env file contains an unmatched quote; no value was displayed.'
        }
        [Environment]::SetEnvironmentVariable($name, $value, [EnvironmentVariableTarget]::Process)
    }
}

$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw 'Project venv not found. Read README.md and complete the reviewed Python 3.12 installation first.'
}

if ($DiagnoseMailru) {
    Write-Host 'Running read-only Mail.ru IMAP preflight; no message bodies will be fetched and no email will be sent.'
    & $python -m app.mailru_diagnostic
    exit $LASTEXITCODE
}

if ($DiagnoseYandex) {
    Write-Host 'Running read-only Yandex diagnostics (IMAP login and WebDAV PROPFIND); no bodies, no writes, no secrets are shown.'
    & $python -m app.yandex_diagnostic
    exit $LASTEXITCODE
}

if ($DiagnoseVoice) {
    Write-Host 'Running local voice preflight only; no second AIC server and no Telegram request.'
    & $python -m app.voice_diagnostic
    exit $LASTEXITCODE
}

Write-Host 'Starting the local-only AIC UI on http://127.0.0.1:8000/'
Write-Host 'Remote channels start only when their credentials and allowlists are configured in .env.'
Write-Host 'Do not expose this service to a LAN/Internet or enable router/firewall forwarding.'
& $python -m uvicorn app.api:app --host 127.0.0.1 --port 8000 --no-server-header --no-access-log
