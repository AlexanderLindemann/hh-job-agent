"""
Юнит-тренировка механики solve_datadome_slider на синтетическом mock'е DataDome.

Проверяет реальные шаги решателя: измерение ручки (#captcha__element div.slider),
вычисление пути до sliderTarget, человек-подобный drag реальными mouse-событиями
и детект 'passed' по #analyticsCaptchaPassed. LLM не используется.
"""
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from playwright.sync_api import sync_playwright
import captcha_solver as cs

MOCK_PATH = os.path.abspath("/Users/aleksandrlindemann/.lmstudio/scratchpads/34/python-runs/8RCF/mock_datadome.html")


def run_mock_test():
    # Mock-страница — это верх-level документ, а не captcha-delivery фрейм:
    # подменяем поиск челлендж-фрейма на саму страницу, чтобы тренировать только механику drag.
    cs.find_datadome_challenge_frame = lambda page: page

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 900, "height": 600})
        page.goto("file://" + MOCK_PATH)
        page.wait_for_timeout(500)

        state, desc = cs.datadome_frame_state(page)
        print(f"Состояние mock'а: {state} ({desc})")
        assert state == "slider", f"Ожидали 'slider', получили {state}"

        ok = cs.solve_datadome_slider(page, max_attempts=2)
        print(f"Результат solve_datadome_slider: {ok}")

        passed = page.evaluate("() => Boolean(document.querySelector('#analyticsCaptchaPassed'))")
        moved = page.evaluate("() => document.querySelector('#captcha__element .slider').style.left")
        print(f"Passed-маркер: {passed}, положение ручки: {moved}")
        assert ok and passed, "Mock-слайдер не пройден"
        print("✅ MECHANIC TEST PASSED: drag дошёл до цели, passed-маркер установлен")
        browser.close()


if __name__ == "__main__":
    run_mock_test()