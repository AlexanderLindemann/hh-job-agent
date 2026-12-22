#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/AlexanderLindemann/hh-job-agent.git"
BRANCH="develop"
WEB_URL="${JOB_AGENT_WEB_URL:-https://hh-job-agent.vercel.app}"

echo "==> HH Job Agent: установка локального моста..."

APP_DIR="$HOME/hh-job-agent"
if [ -f "$APP_DIR/app_server.py" ] && [ -f "$APP_DIR/bridge_launcher.py" ]; then
  echo "==> Использование существующей установки в $APP_DIR..."
elif [ -d "$APP_DIR/.git" ]; then
  echo "==> Обновление установки в $APP_DIR..."
elif [ -d "$APP_DIR" ]; then
  echo "Ошибка: $APP_DIR существует, но не является установкой проекта. Удалите папку и повторите попытку."
  exit 1
else
  echo "==> Клонирование репозитория ($BRANCH) в $APP_DIR..."
  command -v git >/dev/null 2>&1 || { echo "Ошибка: установите git и повторите попытку."; exit 1; }
  git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

cd "$APP_DIR"

if [ -d ".git" ] && [ -f "./bridge_launcher.py" ]; then
  echo "==> Обновление кода агента (origin/$BRANCH)..."
  git fetch origin "$BRANCH" >/dev/null 2>&1 || true
  BAK_DIR=""
  for rf in stages_settings.json stages_order.json custom_stages.json; do
    if git ls-files --error-unmatch "$rf" >/dev/null 2>&1 && [ -f "$rf" ]; then
      BAK_DIR="${BAK_DIR:-$(mktemp -d)}"
      cp "$rf" "$BAK_DIR/$rf"
      git checkout -- "$rf" >/dev/null 2>&1 || true
    fi
  done
  CUR_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  if [ -n "$CUR_BRANCH" ] && [ "$CUR_BRANCH" != "$BRANCH" ]; then
    git checkout "$BRANCH" >/dev/null 2>&1 || git checkout -B "$BRANCH" "origin/$BRANCH" >/dev/null 2>&1 || true
  fi
  if ! git pull --ff-only origin "$BRANCH"; then
    echo "Предупреждение: git pull --ff-only не удался — синхронизируемся с origin/$BRANCH..."
    git reset --hard "origin/$BRANCH"
  fi
  if [ -n "$BAK_DIR" ]; then
    for rf in stages_settings.json stages_order.json custom_stages.json; do
      if [ -f "$BAK_DIR/$rf" ] && [ ! -f "$rf" ]; then
        mv "$BAK_DIR/$rf" "$rf"
      fi
    done
    rm -rf "$BAK_DIR"
  fi
fi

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

if [ -d "frontend" ] && command -v npm >/dev/null 2>&1; then
  echo "==> Сборка интерфейса (frontend/dist) для QR-доступа..."
  (cd frontend && npm install --silent && npm run build) || \
    echo "Предупреждение: не удалось собрать фронтенд — QR-страница на телефоне может быть недоступна"
fi

echo "==> Регистрация протокола hhagent://..."
"$VENV_PY" bridge_launcher.py --register-protocol

echo "==> Перезапуск локального моста и открытие $WEB_URL..."
JOB_AGENT_WEB_URL="$WEB_URL" "$VENV_PY" bridge_launcher.py --restart --open

echo "Готово! Браузер открыт и подключён автоматически."
