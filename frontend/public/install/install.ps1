$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoUrl = "https://github.com/AlexanderLindemann/hh-job-agent.git"
$Branch = "develop"
$WebUrl = if ($env:JOB_AGENT_WEB_URL) { $env:JOB_AGENT_WEB_URL } else { "https://hh-job-agent.vercel.app" }

function Invoke-NativeChecked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @Arguments
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($code -ne 0) {
        throw "Команда завершилась с кодом $code`: $FilePath $($Arguments -join ' ')"
    }
}

Write-Host "==> HH Job Agent: установка локального моста (Windows)..."

$AppDir = Join-Path $HOME "hh-job-agent"
if ((Test-Path ".\app_server.py") -and (Test-Path ".\bridge_launcher.py")) {
    $AppDir = (Get-Location).Path
} elseif (Test-Path (Join-Path $HOME "Desktop\hh-job-agent\app_server.py")) {
    $AppDir = Join-Path $HOME "Desktop\hh-job-agent"
} elseif (-not (Test-Path (Join-Path $AppDir ".git"))) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Host "Ошибка: Git не найден. Установите Git for Windows (https://git-scm.com) и повторите." -ForegroundColor Red
        return
    }
    Write-Host "==> Клонирование репозитория ($Branch) в $AppDir..."
    Invoke-NativeChecked git clone -b $Branch $RepoUrl $AppDir
}

Set-Location $AppDir

if ((Test-Path ".git") -and (Test-Path ".\bridge_launcher.py") -and (Get-Command git -ErrorAction SilentlyContinue)) {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    git pull --ff-only origin $Branch 2>$null | Out-Null
    $ErrorActionPreference = $prevPref
}

# Ищем рабочий Python 3.10+ (отсеиваем заглушку Microsoft Store в WindowsApps)
$PythonCmd = $null
$PythonPrefixArgs = @()
$candidates = @(
    @{ cmd = "py"; prefix = @("-3") },
    @{ cmd = "python"; prefix = @() },
    @{ cmd = "python3"; prefix = @() }
)

foreach ($cand in $candidates) {
    if (-not (Get-Command $cand.cmd -ErrorAction SilentlyContinue)) {
        continue
    }
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $cand.cmd @($cand.prefix + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)")) 2>$null | Out-Null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevPref
    if ($ok) {
        $PythonCmd = $cand.cmd
        $PythonPrefixArgs = $cand.prefix
        break
    }
}

if (-not $PythonCmd) {
    Write-Host "Ошибка: Python 3.10+ не найден. Установите Python 3.10+ (https://www.python.org/downloads/) с опцией 'Add python.exe to PATH' и повторите." -ForegroundColor Red
    return
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "==> Создание .venv..."
    Invoke-NativeChecked $PythonCmd @($PythonPrefixArgs + @("-m", "venv", ".venv"))
}

$VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe"
Write-Host "==> Установка зависимостей Python..."
Invoke-NativeChecked $VenvPy -m pip install --upgrade pip -q
Invoke-NativeChecked $VenvPy -m pip install -r requirements.txt -q

Write-Host "==> Установка браузера Chromium для Playwright..."
Invoke-NativeChecked $VenvPy -m playwright install chromium

Write-Host "==> Регистрация протокола hhagent://..."
Invoke-NativeChecked $VenvPy bridge_launcher.py --register-protocol

Write-Host "==> Запуск локального моста и открытие $WebUrl..."
$env:JOB_AGENT_WEB_URL = $WebUrl
Invoke-NativeChecked $VenvPy bridge_launcher.py --open

Write-Host "Готово! Браузер открыт и подключён автоматически." -ForegroundColor Green
