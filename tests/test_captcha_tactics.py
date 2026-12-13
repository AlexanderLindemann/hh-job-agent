#!/usr/bin/env python3
"""
Юнит-тест универсального диспетчера капчи (captcha_solver.check_and_solve_captcha).

Проверяет реальную цепочку: detect_captcha_tactic() -> выбор решателя тактики ->
результат check_and_solve_captcha(). Мокки только на границе браузера
(детекция капчи, страницы, Vision-инференс) — маршрутизация и бизнес-логика настоящие.

Тактики:
  1. text_image        — 2 слова с картинки -> Vision AI (2 попытки)
  2. interactive_image — выбор картинок -> сразу ручной режим
  3. datadome_slider   — ползунок DataDome -> человек-подобный drag
  4. robot_checkbox    — 'Я не робот' -> автоклик (+ deferral при незаполненных полях)
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from ats import captcha_solver as cs


class FakePage:
    def __init__(self):
        self.timeouts = []

    def wait_for_timeout(self, ms):
        self.timeouts.append(ms)


def _stub_detection(text=False, image=False, datadome_frame=None, checkbox=False):
    """Подменяет функции детекции на границе браузера."""
    cs.is_text_image_captcha_active = lambda page: (text, "текст-заглушка" if text else "")
    cs.is_interactive_image_captcha_active = lambda page: (image, "картинки-заглушка" if image else "")
    cs.find_datadome_challenge_frame = lambda page: datadome_frame
    cs.is_robot_verification_checkbox_checked = lambda page: (checkbox, "чекнут" if checkbox else "")
    cs.is_any_captcha_on_page = lambda page: (text or image or datadome_frame is not None or not checkbox, "любая капча")


def test_no_captcha():
    cs.is_any_captcha_on_page = lambda page: (False, "")
    page = FakePage()
    assert cs.check_and_solve_captcha(page) is True
    print("[OK] Капчи нет — мгновенный True")


def test_text_image_tactic_routes_to_vision():
    _stub_detection(text=True)
    cs.solve_text_captcha_with_vision = lambda page, attempt_num=1, client=None, vision_model=None: (True, "два слова угаданы")
    cs.get_default_llm_and_vision = lambda vision_model_override=None: (None, "vision-model", None)
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест text")
    assert result is True
    print("[OK] Тактика text_image -> Vision AI, капча решена с 1-й попытки")


def test_interactive_image_tactic_routes_to_user():
    _stub_detection(image=True)
    user_called = []
    cs.wait_for_user_captcha = lambda page, reason_desc="": (user_called.append(reason_desc), True)[1]
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест картинки")
    assert result is True and len(user_called) == 1
    print("[OK] Тактика interactive_image -> сразу ручной режим пользователя")


def test_datadome_slider_tactic_solves():
    _stub_detection(datadome_frame="fake-frame")
    cs.datadome_frame_state = lambda frame: ("slider", "слайдер DataDome")
    drag_calls = []
    cs.solve_datadome_slider = lambda page, max_attempts=3: (drag_calls.append(max_attempts), True)[1]
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест datadome")
    assert result is True and drag_calls == [3]
    print("[OK] Тактика datadome_slider -> solve_datadome_slider(3 попытки), принята")


def test_datadome_restricted_goes_to_user():
    _stub_detection(datadome_frame="fake-frame")
    cs.datadome_frame_state = lambda frame: ("restricted", "доступ ограничен")
    user_called = []
    cs.wait_for_user_captcha = lambda page, reason_desc="": (user_called.append(reason_desc), True)[1]
    cs.solve_datadome_slider = lambda page, max_attempts=3: False
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест restricted")
    assert result is True and len(user_called) == 1 and "ограничен" in user_called[0]
    print("[OK] Тактика datadome_slider + restricted -> ручной режим без drag- попыток")


def test_robot_checkbox_already_checked():
    _stub_detection(checkbox=True)
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест чекбокс")
    assert result is True
    print("[OK] Тактика robot_checkbox -> галочка уже отмечена, True")


def test_robot_checkbox_deferral_unfilled_form():
    _stub_detection(checkbox=False)
    cs.has_unfilled_form_fields_near_captcha = lambda page: True
    clicked = []
    cs.solve_robot_verification_or_captcha = lambda page, timeout_sec=4.0: (clicked.append(1), False)[1]
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест deferral")
    assert result is False and clicked == []  # деферрал: агент сначала заполнит поля
    print("[OK] Тактика robot_checkbox + незаполненные поля -> deferral (False), чекбокс не кликался")


def test_robot_checkbox_click_solves():
    _stub_detection(checkbox=False)
    cs.has_unfilled_form_fields_near_captcha = lambda page: False
    states = {"n": 0}

    def _fake_click(page, timeout_sec=4.0):
        states["n"] += 1
        return True, "клик сделан"

    cs.solve_robot_verification_or_captcha = _fake_click
    # после клика галочка отмечена
    cs.is_robot_verification_checkbox_checked = lambda page: (states["n"] >= 1, "чекнут после клика")
    page = FakePage()
    result = cs.check_and_solve_captcha(page, "тест клик")
    assert result is True and states["n"] == 1
    print("[OK] Тактика robot_checkbox -> автоклик сработал с 1-й попытки")


def test_detect_tactic_order():
    """Проверка порядка детекции: текст > картинки > DataDome > чекбокс."""
    _stub_detection(text=True, image=True, datadome_frame="f", checkbox=False)
    t, _ = cs.detect_captcha_tactic(FakePage())
    assert t == "text_image"
    _stub_detection(text=False, image=True, datadome_frame="f", checkbox=False)
    t, _ = cs.detect_captcha_tactic(FakePage())
    assert t == "interactive_image"
    _stub_detection(text=False, image=False, datadome_frame="f", checkbox=True)
    t, _ = cs.detect_captcha_tactic(FakePage())
    assert t == "datadome_slider"
    _stub_detection(text=False, image=False, datadome_frame=None, checkbox=True)
    t, _ = cs.detect_captcha_tactic(FakePage())
    assert t == "robot_checkbox"
    print("[OK] Порядок детекции тактик: text_image > interactive_image > datadome_slider > robot_checkbox")


if __name__ == "__main__":
    test_no_captcha()
    test_text_image_tactic_routes_to_vision()
    test_interactive_image_tactic_routes_to_user()
    test_datadome_slider_tactic_solves()
    test_datadome_restricted_goes_to_user()
    test_robot_checkbox_already_checked()
    test_robot_checkbox_deferral_unfilled_form()
    test_robot_checkbox_click_solves()
    test_detect_tactic_order()
    print("\n=== ВСЕ ТЕСТЫ ДИСПЕТЧЕРА ТАКТИК ПРОЙДЕНЫ ===")