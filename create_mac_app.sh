#!/usr/bin/env bash
set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$PROJECT_DIR/Job Agent.app"
OLD_APP_DIR="$PROJECT_DIR/HH Job Agent.app"

echo "🔨 Создание macOS приложения: $APP_DIR"

# Удаляем старое приложение HH Job Agent.app, если оно существует
if [ -d "$OLD_APP_DIR" ]; then
    echo "🧹 Удаление старого бандла: $OLD_APP_DIR"
    rm -rf "$OLD_APP_DIR"
fi

# Убедимся, что иконка собрана
if [ ! -f "$PROJECT_DIR/assets/AppIcon.icns" ]; then
    echo "🎨 Сборка иконки приложения через assets/generate_icon.py..."
    python3 "$PROJECT_DIR/assets/generate_icon.py"
fi

rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS"
mkdir -p "$APP_DIR/Contents/Resources"

# Копируем скомпилированную иконку в ресурсы бандла
cp "$PROJECT_DIR/assets/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"

cat <<'EOF' > "$APP_DIR/Contents/MacOS/launcher"
#!/usr/bin/env bash
set -e

# Определение рабочей директории проекта:
# 1. Если бандл находится внутри проекта:
APP_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
PARENT_DIR="$(cd "$APP_DIR/.." && pwd)"

if [ -f "$PARENT_DIR/launcher.py" ] && [ -f "$PARENT_DIR/.venv/bin/python" ]; then
    PROJECT_DIR="$PARENT_DIR"
elif [ -f "/Users/aleksandrlindemann/Desktop/hh-job-agent/launcher.py" ]; then
    PROJECT_DIR="/Users/aleksandrlindemann/Desktop/hh-job-agent"
else
    PROJECT_DIR="$PARENT_DIR"
fi

cd "$PROJECT_DIR"

if [ ! -f "$PROJECT_DIR/.venv/bin/python" ]; then
    osascript -e 'display dialog "Не найден виртуальный Python в .venv!\n\nПожалуйста, выполните: python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt" buttons {"OK"} default button "OK" with icon stop with title "Job Agent Error"'
    exit 1
fi

exec "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/launcher.py" "$@"
EOF

chmod +x "$APP_DIR/Contents/MacOS/launcher"

cat <<'EOF' > "$APP_DIR/Contents/Info.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>launcher</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.hhagent.studio</string>
    <key>CFBundleName</key>
    <string>Job Agent</string>
    <key>CFBundleDisplayName</key>
    <string>Job Agent</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>LSMinimumSystemVersion</key>
    <string>10.13</string>
    <key>LSUIElement</key>
    <false/>
</dict>
</plist>
EOF

# Мгновенное применение иконки в Finder через Cocoa API (NSWorkspace.setIcon)
if [ -f "$PROJECT_DIR/assets/icon_1024.png" ]; then
    echo "🌟 Установка иконки бандла в Finder..."
    swift -e "
import Cocoa
let img = NSImage(contentsOfFile: \"$PROJECT_DIR/assets/icon_1024.png\")
_ = NSWorkspace.shared.setIcon(img, forFile: \"$APP_DIR\", options: [])
" 2>/dev/null || true
fi

# Регистрация бандла в LaunchServices macOS
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP_DIR" 2>/dev/null || true
touch "$APP_DIR"

echo "✅ Приложение успешно создано: $APP_DIR"
