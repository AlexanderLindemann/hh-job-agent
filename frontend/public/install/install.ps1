$ErrorActionPreference = "Stop"

$RepoUrl = "https://github.com/AlexanderLindemann/hh-job-agent.git"
$Branch = "develop"
$WebUrl = if ($env:JOB_AGENT_WEB_URL) { $env:JOB_AGENT_WEB_URL } else { "https://hh-job-agent.vercel.app" }

Write-Host "==> HH Job Agent: установка локального моста (Windows)..."

$AppDir = Join-Path $HOME "hh-job-agent"
if ((Test-Path ".\app_server.py") -and (Test-Path ".\bridge_launcher.py")) {
    $AppDir = (Get-Location).Path
} elseif (Test-Path (Join-Path $HOME "Desktop\hh-job-agent\app_server.py")) {
    $AppDir = Join-Path $HOME "Desktop\hh-job-agent"
} elseif (-not (Test-Path (Join-Path $AppDir ".git"))) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Host "Ошибка: Git не найден. Установите Git for Windows (https://git-scm.com) и повторите." -ForegroundColor Red
        exit 1
    }
    Write-Host "==> Клонирование репозитория ($Branch) в $AppDir..."
    git clone -b $Branch $RepoUrl $AppDir
}

Set-Location $AppDir

$PythonExe = $null
foreach ($cmd in @("python", "python3", "py")) {
    $found = Get-Command $cmd -ErrorAction SilentlyContinue
    if ($found) {
        $PythonExe = $found.Source
        break
    }
}

if (-not $PythonExe) {
    Write-Host "Ошибка: Python 3 не найден. Установите Python 3.10+ (python.org) и повторите." -ForegroundColor Red
    exit 1
}

if (-not (Test-Path ".venv")) {
    Write-Host "==> Создание .venv..."
    & $PythonExe -m venv .venv
}

$VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe"
Write-Host "==> Установка зависимостей Python..."
& $VenvPy -m pip install --upgrade pip -q
& $VenvPy -m pip install -r requirements.txt -q

Write-Host "==> Установка браузера Chromium для Playwright..."
& $VenvPy -m playwright install chromium

Write-Host "==> Регистрация протокола hhagent://..."
& $VenvPy bridge_launcher.py --register-protocol

Write-Host "==> Запуск локального моста и открытие $WebUrl..."
$env:JOB_AGENT_WEB_URL = $WebUrl
& $VenvPy bridge_launcher.py --open

Write-Host "Готово! Браузер открыт и подключён автоматически." -ForegroundColor Green
