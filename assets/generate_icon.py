#!/usr/bin/env python3
"""
Generate macOS AppIcon for Job Agent (.svg, .png, and .icns)
Uses Chrome headless for crisp SVG->PNG rasterization,
sips for iconset generation, and iconutil for native .icns compilation.
"""

import os
import shutil
import subprocess
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = ASSETS_DIR.parent

SVG_CONTENT = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024">
  <defs>
    <!-- Drop shadow for squircle -->
    <filter id="shadow-sq" x="-20%" y="-20%" width="140%" height="150%">
      <feDropShadow dx="0" dy="24" stdDeviation="30" flood-color="#020617" flood-opacity="0.65"/>
      <feDropShadow dx="0" dy="6" stdDeviation="10" flood-color="#020617" flood-opacity="0.45"/>
    </filter>

    <!-- Drop shadow for briefcase -->
    <filter id="shadow-case" x="-20%" y="-20%" width="140%" height="140%">
      <feDropShadow dx="0" dy="18" stdDeviation="18" flood-color="#000000" flood-opacity="0.55"/>
    </filter>

    <!-- Core glow -->
    <filter id="glow-core" x="-50%" y="-50%" width="200%" height="200%">
      <feGaussianBlur stdDeviation="20" result="blur1"/>
      <feGaussianBlur stdDeviation="10" result="blur2"/>
      <feMerge>
        <feMergeNode in="blur1"/>
        <feMergeNode in="blur2"/>
        <feMergeNode in="SourceGraphic"/>
      </feMerge>
    </filter>

    <!-- Background: Rich Deep Slate to Midnight Obsidian -->
    <linearGradient id="bgGrad" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#1e293b"/>
      <stop offset="35%" stop-color="#111827"/>
      <stop offset="100%" stop-color="#070a10"/>
    </linearGradient>

    <!-- Squircle Border: Crisp Apple-style metallic / cyan rim -->
    <linearGradient id="borderGrad" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#7dd3fc" stop-opacity="0.75"/>
      <stop offset="25%" stop-color="#818cf8" stop-opacity="0.4"/>
      <stop offset="70%" stop-color="#3b82f6" stop-opacity="0.2"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0.1"/>
    </linearGradient>

    <!-- Ambient Backlight -->
    <radialGradient id="backlight" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#0284c7" stop-opacity="0.4"/>
      <stop offset="60%" stop-color="#4f46e5" stop-opacity="0.2"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0"/>
    </radialGradient>

    <!-- Briefcase Body Gradient: High-vibrancy Electric Cobalt to Deep Indigo -->
    <linearGradient id="caseGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="25%" stop-color="#2563eb"/>
      <stop offset="75%" stop-color="#4338ca"/>
      <stop offset="100%" stop-color="#1e1b4b"/>
    </linearGradient>

    <!-- Briefcase Upper Rim / Bevel -->
    <linearGradient id="rimGrad" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.85"/>
      <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.15"/>
    </linearGradient>

    <!-- Handle Metallic Gradient -->
    <linearGradient id="handleGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#94a3b8"/>
      <stop offset="20%" stop-color="#f8fafc"/>
      <stop offset="45%" stop-color="#64748b"/>
      <stop offset="70%" stop-color="#f8fafc"/>
      <stop offset="100%" stop-color="#94a3b8"/>
    </linearGradient>

    <!-- AI Core Gradient -->
    <linearGradient id="coreAIGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="40%" stop-color="#38bdf8"/>
      <stop offset="100%" stop-color="#06b6d4"/>
    </linearGradient>

    <!-- Radar Target Gradient -->
    <radialGradient id="radarTargetGlow" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.35"/>
      <stop offset="65%" stop-color="#0284c7" stop-opacity="0.15"/>
      <stop offset="100%" stop-color="#0369a1" stop-opacity="0"/>
    </radialGradient>

    <!-- Clip path for squircle -->
    <clipPath id="sqClip">
      <rect x="100" y="100" width="824" height="824" rx="185" ry="185"/>
    </clipPath>
  </defs>

  <!-- Squircle Base with Deep Shadow -->
  <g filter="url(#shadow-sq)">
    <rect x="100" y="100" width="824" height="824" rx="185" ry="185" fill="url(#bgGrad)"/>
    <rect x="100" y="100" width="824" height="824" rx="185" ry="185" fill="none" stroke="url(#borderGrad)" stroke-width="3.5"/>
  </g>

  <!-- Inside Squircle Clipping -->
  <g clip-path="url(#sqClip)">
    <!-- Ambient Luminous Glow behind icon -->
    <circle cx="512" cy="540" r="380" fill="url(#backlight)"/>

    <!-- Subtle Tech Coordinate & Radar Grid -->
    <g opacity="0.09" stroke="#ffffff" stroke-width="1.5">
      <circle cx="512" cy="512" r="390" fill="none" stroke-dasharray="10 8"/>
      <circle cx="512" cy="512" r="270" fill="none" stroke-dasharray="8 6"/>
      <line x1="512" y1="100" x2="512" y2="924"/>
      <line x1="100" y1="512" x2="924" y2="512"/>
    </g>

    <!-- Glass Specular Reflection on top -->
    <ellipse cx="512" cy="115" rx="360" ry="130" fill="#ffffff" opacity="0.08"/>
  </g>

  <!-- Main Symbol: 3D Job Agent Briefcase + AI Target -->
  <g id="briefcase-main" transform="translate(0, 15)">
    <!-- Briefcase Handle Back Base -->
    <path d="M 396 295 C 396 220, 448 185, 512 185 C 576 185, 628 220, 628 295"
          fill="none" stroke="#0f172a" stroke-width="44" stroke-linecap="round"/>
    <!-- Handle Chrome Metal -->
    <path d="M 396 295 C 396 224, 448 190, 512 190 C 576 190, 628 224, 628 295"
          fill="none" stroke="url(#handleGrad)" stroke-width="32" stroke-linecap="round"/>
    <!-- Handle Cyan Specular Centerline -->
    <path d="M 400 295 C 400 228, 450 194, 512 194 C 574 194, 624 228, 624 295"
          fill="none" stroke="#7dd3fc" stroke-width="4" stroke-opacity="0.9" stroke-linecap="round"/>

    <!-- Handle Mounting Plates (Brushed Steel Brackets) -->
    <rect x="372" y="280" width="48" height="38" rx="8" fill="#e2e8f0" stroke="#334155" stroke-width="2.5"/>
    <rect x="604" y="280" width="48" height="38" rx="8" fill="#e2e8f0" stroke="#334155" stroke-width="2.5"/>
    <circle cx="396" cy="299" r="6" fill="#0f172a"/>
    <circle cx="628" cy="299" r="6" fill="#0f172a"/>

    <!-- Briefcase Main Body with Drop Shadow -->
    <g filter="url(#shadow-case)">
      <!-- Main Shell -->
      <rect x="198" y="306" width="628" height="446" rx="74" fill="url(#caseGrad)"/>
      <!-- Crisp Top Rim Highlight -->
      <rect x="200" y="308" width="624" height="442" rx="72" fill="none" stroke="url(#rimGrad)" stroke-width="3.5"/>
    </g>

    <!-- Briefcase Front Flap (Angled Modern Envelope Shield) -->
    <path d="M 198 368 C 198 322, 226 306, 272 306 L 752 306 C 798 306, 826 322, 826 368 L 826 492 C 826 508, 816 524, 798 530 L 546 600 C 524 606, 500 606, 478 600 L 226 530 C 208 524, 198 508, 198 492 Z"
          fill="#0f172a" fill-opacity="0.45"/>
    <!-- Flap Glowing Accent Bevel -->
    <path d="M 198 492 L 478 572 C 500 578, 524 578, 546 572 L 826 492"
          fill="none" stroke="#7dd3fc" stroke-width="4.5" stroke-opacity="0.85"/>

    <!-- Precision Vertical Stitching Lines -->
    <line x1="310" y1="306" x2="310" y2="752" stroke="#7dd3fc" stroke-width="3.5" stroke-opacity="0.4" stroke-dasharray="10 8"/>
    <line x1="714" y1="306" x2="714" y2="752" stroke="#7dd3fc" stroke-width="3.5" stroke-opacity="0.4" stroke-dasharray="10 8"/>

    <!-- Central AI Agent Command Core / Target Radar -->
    <g transform="translate(512, 576)">
      <!-- Outer Target Halo -->
      <circle cx="0" cy="0" r="110" fill="url(#radarTargetGlow)"/>
      <!-- Glowing Cyan Ring -->
      <circle cx="0" cy="0" r="95" fill="#080c14" stroke="#38bdf8" stroke-width="7" filter="url(#glow-core)"/>
      <!-- Inner Orbit Ring -->
      <circle cx="0" cy="0" r="76" fill="#04070e" stroke="#818cf8" stroke-width="2.5" stroke-dasharray="6 4"/>

      <!-- Target Finder Reticle Marks -->
      <line x1="-84" y1="0" x2="-48" y2="0" stroke="#38bdf8" stroke-width="3.5" stroke-linecap="round"/>
      <line x1="48" y1="0" x2="84" y2="0" stroke="#38bdf8" stroke-width="3.5" stroke-linecap="round"/>
      <line x1="0" y1="-84" x2="0" y2="-48" stroke="#38bdf8" stroke-width="3.5" stroke-linecap="round"/>
      <line x1="0" y1="48" x2="0" y2="84" stroke="#38bdf8" stroke-width="3.5" stroke-linecap="round"/>

      <!-- Brilliant AI Agent Spark (Star Core) -->
      <path d="M 0 -42 C 0 -13, 13 0, 42 0 C 13 0, 0 13, 0 42 C 0 13, -13 0, -42 0 C -13 0, 0 -13, 0 -42 Z"
            fill="url(#coreAIGrad)" filter="url(#glow-core)"/>
      <!-- Supernova White Center Point -->
      <circle cx="0" cy="0" r="8" fill="#ffffff" filter="url(#glow-core)"/>
    </g>

    <!-- Bottom Status LED Console -->
    <g transform="translate(512, 708)">
      <rect x="-84" y="0" width="168" height="13" rx="6.5" fill="#080c14" stroke="#38bdf8" stroke-width="1.8" stroke-opacity="0.6"/>
      <circle cx="-54" cy="6.5" r="3.8" fill="#10b981" filter="url(#glow-core)"/>
      <circle cx="-27" cy="6.5" r="3.8" fill="#38bdf8"/>
      <circle cx="0" cy="6.5" r="3.8" fill="#38bdf8"/>
      <circle cx="27" cy="6.5" r="3.8" fill="#38bdf8"/>
      <circle cx="54" cy="6.5" r="3.8" fill="#818cf8"/>
    </g>
  </g>
</svg>
"""

def generate_icons():
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    svg_path = ASSETS_DIR / "icon.svg"
    png_path = ASSETS_DIR / "icon_1024.png"
    icns_path = ASSETS_DIR / "AppIcon.icns"
    tmp_html = ASSETS_DIR / "_temp_icon.html"
    iconset_dir = ASSETS_DIR / "AppIcon.iconset"

    print("🎨 1. Сохранение векторного SVG...")
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(SVG_CONTENT)

    print("📸 2. Рендеринг мастер-изображения 1024x1024 (Google Chrome headless)...")
    html_markup = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body {{ margin: 0; padding: 0; background: transparent; overflow: hidden; }}
  svg {{ display: block; width: 1024px; height: 1024px; }}
</style>
</head>
<body>
{SVG_CONTENT}
</body>
</html>
"""
    with open(tmp_html, "w", encoding="utf-8") as f:
        f.write(html_markup)

    chrome_cmd = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "--headless",
        "--disable-gpu",
        "--default-background-color=00000000",
        "--window-size=1024,1024",
        f"--screenshot={png_path}",
        str(tmp_html)
    ]
    subprocess.run(chrome_cmd, check=True)
    if tmp_html.exists():
        tmp_html.unlink()

    print("📐 3. Генерация набора иконок iconset (sips)...")
    if iconset_dir.exists():
        shutil.rmtree(iconset_dir)
    iconset_dir.mkdir(parents=True, exist_ok=True)

    sizes = [
        (16, "icon_16x16.png"),
        (32, "icon_16x16@2x.png"),
        (32, "icon_32x32.png"),
        (64, "icon_32x32@2x.png"),
        (128, "icon_128x128.png"),
        (256, "icon_128x128@2x.png"),
        (256, "icon_256x256.png"),
        (512, "icon_256x256@2x.png"),
        (512, "icon_512x512.png"),
        (1024, "icon_512x512@2x.png"),
    ]

    for sz, name in sizes:
        dest = iconset_dir / name
        subprocess.run(
            ["sips", "-z", str(sz), str(sz), str(png_path), "--out", str(dest)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True
        )

    print("🍎 4. Компиляция нативного macOS AppIcon.icns (iconutil)...")
    subprocess.run(["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)], check=True)

    # Очистка временного iconset
    shutil.rmtree(iconset_dir)

    print(f"✅ Успешно создано: {icns_path} ({icns_path.stat().st_size} байт)")

if __name__ == "__main__":
    generate_icons()
