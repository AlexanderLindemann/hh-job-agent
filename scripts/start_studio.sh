#!/usr/bin/env bash
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

echo "Запуск Job Agent Studio..."
exec "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/launcher.py" "$@"
