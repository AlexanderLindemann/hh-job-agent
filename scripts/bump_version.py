#!/usr/bin/env python3
"""
Автоматический подъём SemVer-версии проекта (MAJOR.MINOR.PATCH) на каждый коммит
в зависимости от объёма staged-изменений.

Правила инкремента (по `git diff --cached --numstat`, исключая сами файлы версии):
- MINOR (X.(Y+1).0): >= 250 изменённых строк ИЛИ >= 6 изменённых файлов.
- PATCH (X.Y.(Z+1)): любые меньшие непустые изменения (< 250 строк и < 6 файлов).

Обновляет корневой файл `VERSION` и поле `"version"` в `frontend/package.json`,
затем добавляет оба файла в текущий индекс (`git add`), если запущен из pre-commit.
Пропускается при merge/rebase/cherry-pick и при `SKIP_VERSION_BUMP=1`.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Tuple

PROJECT_DIR = Path(__file__).resolve().parent.parent
VERSION_FILE = PROJECT_DIR / "VERSION"
FRONTEND_PKG_FILE = PROJECT_DIR / "frontend" / "package.json"

MINOR_LINES_THRESHOLD = 250
MINOR_FILES_THRESHOLD = 6

VERSION_OWNED_PATHS = {"VERSION", "frontend/package.json"}


def parse_semver(raw: str) -> Tuple[int, int, int]:
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)\s*$", str(raw or ""))
    if not m:
        return (1, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def read_current_version(project_dir: Path = PROJECT_DIR) -> str:
    vf = project_dir / "VERSION"
    if vf.exists():
        txt = vf.read_text(encoding="utf-8").strip()
        if re.match(r"^\d+\.\d+\.\d+$", txt):
            return txt
    pkg = project_dir / "frontend" / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            v = str(data.get("version") or "").strip()
            if re.match(r"^\d+\.\d+\.\d+$", v):
                return v
        except Exception:
            pass
    return "1.0.0"


def compute_next_version(current_version: str, files_changed: int, lines_changed: int) -> str:
    major, minor, patch = parse_semver(current_version)
    if files_changed <= 0 and lines_changed <= 0:
        return f"{major}.{minor}.{patch}"
    if lines_changed >= MINOR_LINES_THRESHOLD or files_changed >= MINOR_FILES_THRESHOLD:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def get_staged_diff_stats(project_dir: Path = PROJECT_DIR) -> Tuple[int, int]:
    res = subprocess.run(
        ["git", "diff", "--cached", "--numstat"],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        return (0, 0)

    files_changed = 0
    lines_changed = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel_path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if rel_path in VERSION_OWNED_PATHS:
            continue
        files_changed += 1
        if added_s.isdigit():
            lines_changed += int(added_s)
        if deleted_s.isdigit():
            lines_changed += int(deleted_s)
    return (files_changed, lines_changed)


def write_version_files(new_version: str, project_dir: Path = PROJECT_DIR) -> None:
    vf = project_dir / "VERSION"
    vf.write_text(f"{new_version}\n", encoding="utf-8")

    pkg = project_dir / "frontend" / "package.json"
    if pkg.exists():
        raw = pkg.read_text(encoding="utf-8")
        updated = re.sub(
            r'("version"\s*:\s*")[^"]*(")',
            rf'\g<1>{new_version}\g<2>',
            raw,
            count=1,
        )
        if updated != raw:
            pkg.write_text(updated, encoding="utf-8")


def _is_git_special_operation(project_dir: Path) -> bool:
    git_dir = project_dir / ".git"
    if git_dir.is_file():
        return False
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if (git_dir / marker).exists():
            return True
    return False


def main() -> int:
    if os.environ.get("SKIP_VERSION_BUMP", "").strip() in ("1", "true", "yes"):
        return 0
    if _is_git_special_operation(PROJECT_DIR):
        return 0

    files_changed, lines_changed = get_staged_diff_stats(PROJECT_DIR)
    if files_changed == 0:
        return 0

    current = read_current_version(PROJECT_DIR)
    nxt = compute_next_version(current, files_changed, lines_changed)
    if nxt == current:
        return 0

    write_version_files(nxt, PROJECT_DIR)
    subprocess.run(
        ["git", "add", "VERSION", "frontend/package.json"],
        cwd=str(PROJECT_DIR),
        check=False,
    )
    bump_kind = "minor" if nxt.endswith(".0") and parse_semver(nxt)[1] > parse_semver(current)[1] else "patch"
    print(f"[version] {current} -> {nxt} ({bump_kind}: {files_changed} files, {lines_changed} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
