"""Общий раннер этапов пайплайна.

Этапы запускаются как подпроцессы (STAGES_CONFIG в app_server.py). При остановке
пользователем app_server отправляет подпроцессу SIGINT, что вызывает KeyboardInterrupt
в любом месте Playwright-цепочки. Без перехвата Python печатает полный трейсбек в лог UI —
это шум. Контекстный менеджер stage_entry() перехватывает KeyboardInterrupt и печатает
одну краткую строку вместо трейсбека (AGENTS.md §4: лаконичное логирование). Код выхода
не влияет на статус этапа: оркестратор трактует остановку как пользовательскую по
stop_requested (app_server.PipelineManager.stop()).
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import sys
from contextlib import contextmanager

STOP_MESSAGE = "Этап остановлен пользователем (SIGINT)."


@contextmanager
def stage_entry():
    """Оборачивает тело `if __name__ == "__main__"` скрипта этапа."""
    try:
        yield
    except KeyboardInterrupt:
        print(STOP_MESSAGE)
        sys.exit(0)