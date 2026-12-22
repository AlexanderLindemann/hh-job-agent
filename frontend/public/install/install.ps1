$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
$userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
$env:Path = (@($machinePath, $userPath, $env:Path) | Where-Object { $_ }) -join ";"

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
if ((Test-Path (Join-Path $AppDir "app_server.py")) -and (Test-Path (Join-Path $AppDir "bridge_launcher.py"))) {
    Write-Host "==> Использование существующей установки в $AppDir..."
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
    Write-Host "==> Обновление кода агента (origin/$Branch)..."
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    git fetch origin $Branch 2>$null | Out-Null

    # В старых версиях рантайм-конфиги этапов были в git — сохраняем локальные настройки пользователя,
    # сбрасываем отслеживаемую копию для чистого fast-forward и возвращаем файл обратно (теперь он в .gitignore).
    $legacyRuntimeFiles = @("stages_settings.json", "stages_order.json", "custom_stages.json")
    $savedLegacy = @{}
    foreach ($rf in $legacyRuntimeFiles) {
        $tracked = git ls-files $rf 2>$null
        if ($tracked -and (Test-Path $rf)) {
            $tmpCopy = Join-Path $env:TEMP ("hh_agent_bak_" + $rf)
            Copy-Item -Path $rf -Destination $tmpCopy -Force -ErrorAction SilentlyContinue
            $savedLegacy[$rf] = $tmpCopy
            git checkout -- $rf 2>$null | Out-Null
        }
    }

    $curBranch = (git rev-parse --abbrev-ref HEAD 2>$null)
    if ($curBranch -and $curBranch.Trim() -ne $Branch) {
        git checkout $Branch 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            git checkout -B $Branch "origin/$Branch" 2>$null | Out-Null
        }
    }
    git pull --ff-only origin $Branch
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Предупреждение: git pull --ff-only не удался — принудительно синхронизируемся с origin/$Branch..." -ForegroundColor Yellow
        git reset --hard "origin/$Branch"
    }

    foreach ($rf in $savedLegacy.Keys) {
        $tmpCopy = $savedLegacy[$rf]
        if ((Test-Path $tmpCopy) -and (-not (Test-Path $rf))) {
            Move-Item -Path $tmpCopy -Destination $rf -Force -ErrorAction SilentlyContinue
        } elseif (Test-Path $tmpCopy) {
            Remove-Item -Path $tmpCopy -Force -ErrorAction SilentlyContinue
        }
    }
    $ErrorActionPreference = $prevPref
}

function Resolve-Python310 {
    $candidates = @()
    foreach ($cmd in @("python", "python3", "py")) {
        $gc = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($gc -and $gc.Source -and ($gc.Source -notlike "*\WindowsApps\*")) {
            $candidates += $gc.Source
        }
    }

    $patterns = @()
    if ($env:LOCALAPPDATA) {
        $patterns += (Join-Path $env:LOCALAPPDATA "Programs\Python\Python*\python.exe")
        $patterns += (Join-Path $env:LOCALAPPDATA "Python\pythoncore-*\python.exe")
    }
    if ($env:ProgramFiles) {
        $patterns += (Join-Path $env:ProgramFiles "Python*\python.exe")
    }
    if (${env:ProgramFiles(x86)}) {
        $patterns += (Join-Path ${env:ProgramFiles(x86)} "Python*\python.exe")
    }
    $patterns += "C:\Python*\python.exe"

    foreach ($pat in $patterns) {
        Get-Item -Path $pat -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending |
            ForEach-Object { $candidates += $_.FullName }
    }

    foreach ($exe in ($candidates | Select-Object -Unique)) {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $outLines = & $exe -c "import sys; print(sys.version_info[0]); print(sys.version_info[1]); print(sys.executable)" 2>$null
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = $prevPref
        if ($exitCode -eq 0 -and $outLines -and $outLines.Count -ge 3) {
            $maj = 0
            $min = 0
            if ([int]::TryParse($outLines[0].ToString().Trim(), [ref]$maj) -and [int]::TryParse($outLines[1].ToString().Trim(), [ref]$min)) {
                if (($maj -gt 3) -or ($maj -eq 3 -and $min -ge 10)) {
                    $resolved = $outLines[2].ToString().Trim()
                    if ($resolved -and (Test-Path $resolved)) {
                        return $resolved
                    }
                }
            }
        }
    }
    return $null
}

$PythonExe = Resolve-Python310

if (-not $PythonExe) {
    Write-Host "Ошибка: Python 3.10+ не найден. Установите Python 3.10+ (https://www.python.org/downloads/) с опцией 'Add python.exe to PATH' и повторите." -ForegroundColor Red
    return
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "==> Создание .venv ($PythonExe)..."
    Invoke-NativeChecked $PythonExe -m venv .venv
}

$VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe"

# Останавливаем уже запущенный старый мост до pip install, чтобы Windows не блокировала .pyd-файлы
try {
    $bridgePids = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($bp in $bridgePids) {
        $cl = (Get-CimInstance Win32_Process -Filter "ProcessId=$bp" -ErrorAction SilentlyContinue).CommandLine
        if ($cl -and $cl -like "*app_server.py*") {
            Write-Host "==> Остановка предыдущей версии агента (PID $bp)..."
            Stop-Process -Id $bp -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 600
        }
    }
} catch {
}

Write-Host "==> Установка зависимостей Python..."
Invoke-NativeChecked $VenvPy -m pip install --upgrade pip -q
Invoke-NativeChecked $VenvPy -m pip install -r requirements.txt -q

Write-Host "==> Установка браузера Chromium для Playwright..."
Invoke-NativeChecked $VenvPy -m playwright install chromium

if ((Test-Path ".\frontend\package.json") -and (Get-Command npm -ErrorAction SilentlyContinue)) {
    Write-Host "==> Сборка интерфейса (frontend/dist) для QR-доступа..."
    Push-Location frontend
    try {
        Invoke-NativeChecked npm install --silent
        Invoke-NativeChecked npm run build
    } catch {
        Write-Host "Предупреждение: не удалось собрать фронтенд — QR-страница на телефоне может быть недоступна" -ForegroundColor Yellow
    } finally {
        Pop-Location
    }
}

Write-Host "==> Регистрация протокола hhagent://..."
Invoke-NativeChecked $VenvPy bridge_launcher.py --register-protocol

Write-Host "==> Перезапуск локального моста и открытие $WebUrl..."
$env:JOB_AGENT_WEB_URL = $WebUrl
Invoke-NativeChecked $VenvPy bridge_launcher.py --restart --open

Write-Host "Готово! Браузер открыт и подключён автоматически." -ForegroundColor Green
