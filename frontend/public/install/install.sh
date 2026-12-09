#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/AlexanderLindemann/hh-job-agent.git"
BRANCH="develop"
WEB_URL="${JOB_AGENT_WEB_URL:-https://hh-job-agent.vercel.app}"

echo "==> HH Job Agent: установка локального моста..."

# Определяем папку проекта: текущая, ~/Desktop/hh-job-agent или ~/hh-job-agent
if [ -f "./app_server.py" ] && [ -f "./bridge_launcher.py" ]; then
  APP_DIR="$(pwd)"
elif [ -f "$HOME/Desktop/hh-job-agent/app_server.py" ]; then
  APP_DIR="$HOME/Desktop/hh-job-agent"
elif [ -d "$HOME/hh-job-agent/.git" ]; then
  APP_DIR="$HOME/hh-job-agent"
else
  APP_DIR="$HOME/hh-job-agent"
  echo "==> Клонирование репозитория ($BRANCH) в $APP_DIR..."
  command -v git >/dev/null 2>&1 || { echo "Ошибка: установите git и повторите попытку."; exit 1; }
  git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

cd "$APP_DIR"

if [ -d ".git" ] && [ -f "./bridge_launcher.py" ]; then
  git pull --ff-only origin "$BRANCH" >/dev/null 2>&1 || true
fi

# Поиск Python 3
PYTHON_BIN=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v "$cand")"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "Ошибка: Python 3 не найден. Установите Python 3.10+ (https://www.python.org/downloads/) и повторите запуск."
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "==> Создание виртуального окружения (.venv)..."
  "$PYTHON_BIN" -m venv .venv
fi

VENV_PY="$APP_DIR/.venv/bin/python"
echo "==> Установка зависимостей Python..."
"$VENV_PY" -m pip install --upgrade pip -q
"$VENV_PY" -m pip install -r requirements.txt -q

echo "==> Установка браузера Chromium для Playwright..."
"$VENV_PY" -m playwright install chromium

# frontend/dist не хранится в git — собираем его, чтобы QR-доступ с телефона работал сразу
if [ -d "frontend" ] && command -v npm >/dev/null 2>&1; then
  echo "==> Сборка интерфейса (frontend/dist) для QR-доступа..."
  (cd frontend && npm install --silent && npm run build) || \
    echo "Предупреждение: не удалось собрать фронтенд — QR-страница на телефоне может быть недоступна"
fi

echo "==> Регистрация протокола hhagent://..."
"$VENV_PY" bridge_launcher.py --register-protocol

echo "==> Запуск локального моста и открытие $WEB_URL..."
JOB_AGENT_WEB_URL="$WEB_URL" "$VENV_PY" bridge_launcher.py --open

echo "✅ Готово! Браузер открыт и подключён автоматически."
