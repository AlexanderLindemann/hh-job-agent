#!/usr/bin/env python3
"""
HH Job Agent - Real-Time Interactive Browser Screencast & State Streamer
Transmits live Chrome DevTools Protocol (CDP) screencast frames and browser state
directly to app_server.py (FastAPI) for instant rendering in the Studio UI,
and dispatches user click/type interactions back to Playwright.
"""

import os
import sys
import time
import json
import base64
import threading
from typing import Optional, Dict, Any
from urllib.request import Request, urlopen
from urllib.error import URLError

SERVER_PORT = int(os.environ.get("PORT", 8000))
SERVER_URL = f"http://127.0.0.1:{SERVER_PORT}"
FRAME_ENDPOINT = f"{SERVER_URL}/api/browser/frame"

_active_streamer: Optional['BrowserStreamer'] = None

def get_active_streamer() -> Optional['BrowserStreamer']:
    global _active_streamer
    return _active_streamer

def update_stream(action: str = None, url: str = None, title: str = None, score: float = None, page=None):
    """Глобальный хелпер для обновления статуса трансляции из любого модуля."""
    streamer = get_active_streamer()
    if streamer:
        streamer.update(action=action, url=url, title=title, score=score)
        target = page or streamer.active_page
        if target:
            try:
                if not target.is_closed():
                    streamer.snap_and_send(target, action=action)
            except Exception:
                pass

def dispatch_interaction(event_data: Dict[str, Any]) -> bool:
    """Пробрасывает клик или ввод текста от пользователя из Web UI в активный Playwright."""
    streamer = get_active_streamer()
    if not streamer:
        return False
    return streamer.handle_interaction(event_data)

def capture_page_screenshot(page, **kwargs) -> Optional[bytes]:
    """
    Безопасно снимает скриншот страницы Playwright без конфликта с активным CDP Screencast:
    если на странице работает Page.startScreencast, временно ставит его на паузу,
    делает снимок и возобновляет поток в finally. При сбое использует последний кадр CDP.
    """
    if not page:
        return None
    streamer = get_active_streamer()
    paused_cdp = False
    if streamer and streamer.cdp_session and streamer.active_page == page and not streamer.is_screencast_paused:
        try:
            streamer.pause_screencast()
            paused_cdp = True
            time.sleep(0.05)
        except Exception:
            paused_cdp = False

    try:
        return page.screenshot(**kwargs)
    except Exception:
        if streamer and streamer.latest_frame:
            try:
                return base64.b64decode(streamer.latest_frame)
            except Exception:
                pass
        return None
    finally:
        if paused_cdp and streamer:
            try:
                streamer.resume_screencast()
            except Exception:
                pass

class BrowserStreamer:
    """
    Потоковый транслятор экрана Playwright в Studio Web UI.
    Подключается к сессии браузера через Chrome DevTools Protocol (CDP Page.startScreencast),
    снимает аппаратные JPEG-кадры из памяти Chromium
    и передает их в веб-интерфейс без всплывающих окон на рабочем столе.
    Также принимает клики и ввод текста обратно от пользователя.
    """
    def __init__(self, stage_name: str = "AGENT"):
        global _active_streamer
        self.stage_name = stage_name
        self.latest_frame: Optional[str] = None
        self.current_url: str = ""
        self.current_title: str = ""
        self.current_action: str = ""
        self.current_score: Optional[float] = None
        self.is_active = True
        self.cdp_session = None
        self.active_page = None
        self.active_context = None
        self.session_generation: int = 0
        self.is_page_locked: bool = False
        self.lock = threading.RLock()
        self.has_new_data = False
        self.interaction_queue = []
        self.last_cdp_frame_time: float = 0.0
        self.last_sent_time: float = 0.0
        self.is_screencast_paused: bool = False
        _active_streamer = self

        # Фоновый поток для неблокирующей плавной отправки кадров
        self.sender_thread = threading.Thread(target=self._sender_loop, daemon=True)
        self.sender_thread.start()

    def lock_to_page(self, page):
        """Блокирует переключение стримера на другие вкладки во время решения капчи или модальных форм."""
        with self.lock:
            self.is_page_locked = True
            if self.active_page != page:
                self.attach(page)

    def unlock_page(self):
        """Снимает блокировку переключения вкладок."""
        with self.lock:
            self.is_page_locked = False

    def pause_screencast(self):
        """Временно приостанавливает поток CDP Screencast на время тяжелых вычислений (LLM), чтобы не переполнять сокет."""
        with self.lock:
            self.is_screencast_paused = True
            if self.cdp_session:
                try:
                    self.cdp_session.send("Page.stopScreencast")
                except Exception:
                    pass

    def resume_screencast(self):
        """Возобновляет поток CDP Screencast после завершения тяжелых вычислений (LLM)."""
        with self.lock:
            self.is_screencast_paused = False
            if self.cdp_session and self.active_page:
                try:
                    if not self.active_page.is_closed():
                        self.cdp_session.send("Page.startScreencast", {
                            "format": "jpeg",
                            "quality": 55,
                            "maxWidth": 720,
                            "maxHeight": 1280,
                            "everyNthFrame": 4
                        })
                except Exception:
                    pass

    def _init_cdp(self, page):
        """Подключает Chrome DevTools Protocol (CDP) Page.startScreencast для аппаратного захвата кадров в реальном времени."""
        if self.cdp_session:
            try:
                self.cdp_session.send("Page.stopScreencast")
            except Exception:
                pass
            try:
                self.cdp_session.detach()
            except Exception:
                pass
            self.cdp_session = None

        if not page:
            return

        try:
            if page.is_closed():
                return
            session = page.context.new_cdp_session(page)
            self.cdp_session = session
            self.session_generation += 1
            current_gen = self.session_generation

            def on_screencast_frame(event):
                if not self.is_active or self.session_generation != current_gen or self.is_screencast_paused:
                    return
                self.last_cdp_frame_time = time.time()
                b64_data = event.get("data")
                session_id = event.get("sessionId")
                if b64_data:
                    with self.lock:
                        self.latest_frame = b64_data
                        self.has_new_data = True

                # Подтверждаем получение кадра CDP для непрерывного потока
                if session_id and self.cdp_session and self.session_generation == current_gen:
                    try:
                        session.send("Page.screencastFrameAck", {"sessionId": session_id})
                    except Exception:
                        pass

            session.on("Page.screencastFrame", on_screencast_frame)
            def on_close():
                if self.session_generation == current_gen:
                    self.cdp_session = None
            try:
                session.on("close", on_close)
            except Exception:
                pass
            session.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": 55,
                "maxWidth": 720,
                "maxHeight": 1280,
                "everyNthFrame": 4
            })
            print("🎥 [STREAM] CDP Screencast активирован (аппаратный захват кадров 5 FPS).")
        except Exception as e:
            print(f"ℹ️ [STREAM] CDP Screencast недоступен ({e}), используется режим снимков.")

    def attach(self, page, context=None, target_url: str = None):
        """Подключает стример к переданной странице Playwright."""
        try:
            if not page:
                return
            try:
                if page.is_closed():
                    return
            except Exception:
                return

            if self.is_page_locked and self.active_page and not getattr(self.active_page, "is_closed", lambda: True)() and self.active_page != page:
                print(f"🔒 [STREAM] Стример заблокирован на активной форме/капче. Переключение на другую страницу проигнорировано.")
                return

            self.active_page = page
            if context is None:
                context = page.context
            self.active_context = context

            if target_url:
                with self.lock:
                    self.current_url = target_url
                    self.has_new_data = True

            # Автоматическое отслеживание открытия новых вкладок (вешаем не более 1 раза на контекст)
            def handle_new_page(new_p):
                if self.is_page_locked:
                    print(f"🔒 [STREAM] Стример заблокирован на капче/форме. Новая вкладка {getattr(new_p, 'url', '')} проигнорирована.")
                    return
                try:
                    curr_url = getattr(new_p, "url", "") or ""
                    # Если открылась пустая вкладка (about:blank), ждем загрузки реального URL
                    if not curr_url or "about:blank" in curr_url:
                        def on_dom(target=new_p):
                            try:
                                if self.is_page_locked:
                                    return
                                t_url = target.url or ""
                                if t_url and "about:blank" not in t_url:
                                    print(f"📑 [STREAM] Вкладка загрузила URL: {t_url}. Переключение стримера...")
                                    self.attach(target, context)
                            except Exception:
                                pass
                        new_p.once("domcontentloaded", on_dom)
                        return
                except Exception:
                    pass
                print(f"📑 [STREAM] Открыта новая вкладка: {getattr(new_p, 'url', '')}. Переключение стримера...")
                self.attach(new_p, context)

            try:
                if not getattr(context, "_streamer_page_listener_attached", False):
                    context.on("page", handle_new_page)
                    setattr(context, "_streamer_page_listener_attached", True)
            except Exception:
                pass

            # Подключаем CDP Screencast для аппаратного видеопотока
            self._init_cdp(page)

            # Обновляем текущий URL и делаем стартовый снимок если CDP не активен
            try:
                curr_url = getattr(page, "url", "") or ""
                if curr_url and "about:blank" not in curr_url:
                    with self.lock:
                        self.current_url = target_url or curr_url
                        self.has_new_data = True
                if not self.cdp_session and curr_url and "about:blank" not in curr_url:
                    self.snap_and_send(page, f"Открытие: {target_url or curr_url}")
            except Exception:
                pass
            print("🎥 [STREAM] Сессия трансляции экрана активирована в Studio.")

        except Exception as e:
            print(f"⚠️ [STREAM] Ошибка инициализации стримера: {e}")

    def update(self, action: str = None, url: str = None, title: str = None, score: float = None):
        """Обновляет статус действия и URL для трансляции в интерфейс."""
        with self.lock:
            if action is not None:
                self.current_action = action
            if url is not None:
                self.current_url = url
            if title is not None:
                self.current_title = title
            if score is not None:
                self.current_score = score
            self.has_new_data = True

    def snap_and_send(self, page=None, action: str = None, force: bool = False):
        """Принудительно делает снимок экрана и немедленно отправляет в UI."""
        target_page = page or self.active_page
        if not target_page:
            return
        try:
            if target_page.is_closed():
                return
            curr_url = ""
            try:
                curr_url = target_page.url or ""
            except Exception:
                pass
            if curr_url and "about:blank" in curr_url:
                return

            with self.lock:
                if action:
                    self.current_action = action
                if curr_url:
                    self.current_url = curr_url
                self.has_new_data = True

            # Если аппаратный CDP Screencast активен, НЕ вызываем page.screenshot(),
            # так как параллельный вызов Page.captureScreenshot во время активного Page.startScreencast
            # приводит к сбою сессии/падению Chromium на macOS.
            if self.cdp_session and self.active_page == target_page:
                return

            try:
                img_bytes = target_page.screenshot(type="jpeg", quality=65)
                b64 = base64.b64encode(img_bytes).decode("ascii")
                with self.lock:
                    self.latest_frame = b64
                    self.has_new_data = True
            except Exception:
                pass
        except Exception:
            pass

    def handle_interaction(self, event_data: Dict[str, Any]) -> bool:
        """Выполняет клик, ввод текста или скролл на реальной странице Playwright."""
        if not self.active_page or self.active_page.is_closed():
            return False

        ev_type = event_data.get("type", "click")
        try:
            if ev_type == "click":
                x = event_data.get("x", 0)
                y = event_data.get("y", 0)
                self.active_page.mouse.click(x, y)
                # Быстрый снимок сразу после клика для мгновенного отклика UI
                time.sleep(0.08)
                self.snap_and_send(self.active_page, f"Клик пользователя ({x}, {y})")
                return True

            elif ev_type == "type":
                text = event_data.get("text", "")
                if text:
                    self.active_page.keyboard.type(text)
                    self.snap_and_send(self.active_page, f"Ввод текста: {text[:20]}")
                    return True

            elif ev_type == "key":
                key = event_data.get("key", "")
                if key:
                    self.active_page.keyboard.press(key)
                    self.snap_and_send(self.active_page, f"Нажатие клавиши: {key}")
                    return True

            elif ev_type == "scroll":
                delta_y = event_data.get("deltaY", 100)
                delta_x = event_data.get("deltaX", 0)
                x = event_data.get("x")
                y = event_data.get("y")
                
                # Позиционируем мышь, если координаты переданы, иначе по центру экрана (чтобы не попадать в fixed header)
                if x is not None and y is not None:
                    try:
                        self.active_page.mouse.move(x, y)
                    except Exception:
                        pass
                else:
                    try:
                        vp = self.active_page.viewport_size
                        if vp:
                            self.active_page.mouse.move(vp["width"] / 2, vp["height"] / 2)
                    except Exception:
                        pass

                # 1. Посылаем wheel событие в активный элемент под курсором
                try:
                    self.active_page.mouse.wheel(delta_x, delta_y)
                except Exception:
                    pass

                # 2. Гарантированный fallback через window.scrollBy
                try:
                    self.active_page.evaluate(f"window.scrollBy({delta_x}, {delta_y})")
                except Exception:
                    pass

                time.sleep(0.05)
                self.snap_and_send(self.active_page, "Прокрутка страницы")
                return True

        except Exception as e:
            print(f"⚠️ [STREAM] Ошибка выполнения интерактивного действия ({ev_type}): {e}")
            return False

        return False

    def _sender_loop(self):
        """Оптимизированный фоновый цикл отправки кадров (4-5 FPS, ~120KB/s трафика)."""
        while self.is_active:
            payload = None
            now = time.time()
            with self.lock:
                # Отправляем при наличии новых данных или каждые 2.0 секунды для keepalive синхронизации состояния
                if self.has_new_data or (now - self.last_sent_time > 2.0 and self.latest_frame):
                    payload = {
                        "frame": self.latest_frame,
                        "url": self.current_url,
                        "title": self.current_title,
                        "action": self.current_action,
                        "score": self.current_score,
                        "platform": self.stage_name
                    }
                    self.has_new_data = False
                    self.last_sent_time = now

            if payload:
                try:
                    raw_data = json.dumps(payload).encode("utf-8")
                    req = Request(
                        FRAME_ENDPOINT,
                        data=raw_data,
                        headers={"Content-Type": "application/json"},
                        method="POST"
                    )
                    with urlopen(req, timeout=0.6) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                        incoming = res.get("interactions")
                        if incoming and isinstance(incoming, list):
                            with self.lock:
                                self.interaction_queue.extend(incoming)
                except Exception:
                    pass

            time.sleep(0.18)  # ~5 FPS: плавное видео без перегрузки CPU и сети

    def process_interactions(self, page=None) -> int:
        """
        Вызывается в основном потоке Playwright (во время пауз, ожидания капчи или шагов).
        Выполняет клики и действия, пришедшие от пользователя из Studio UI.
        """
        target_page = page or self.active_page
        if not target_page:
            return 0
        try:
            if target_page.is_closed():
                return 0
        except Exception:
            return 0

        to_process = []
        with self.lock:
            if self.interaction_queue:
                to_process = list(self.interaction_queue)
                self.interaction_queue.clear()

        executed = 0
        for ev in to_process:
            ev_type = ev.get("type", "click")
            try:
                if ev_type == "click":
                    x = ev.get("x", 0)
                    y = ev.get("y", 0)
                    target_page.mouse.click(x, y)
                    executed += 1
                elif ev_type == "type":
                    text = ev.get("text", "")
                    if text:
                        target_page.keyboard.type(text)
                        executed += 1
                elif ev_type == "captcha_text":
                    text = ev.get("text", "")
                    if text:
                        try:
                            from captcha_solver import fill_and_submit_text_captcha
                            print(f"⌨️ [Streamer] Получен ввод капчи из интерфейса: '{text}'. Заполняем форму...")
                            fill_and_submit_text_captcha(target_page, text)
                            executed += 1
                        except Exception as e_cap:
                            print(f"⚠️ [Streamer] Ошибка при вводе капчи: {e_cap}")
                elif ev_type == "key":
                    key = ev.get("key", "")
                    if key:
                        target_page.keyboard.press(key)
                        executed += 1
                elif ev_type == "scroll":
                    delta_y = ev.get("deltaY", 100)
                    target_page.mouse.wheel(0, delta_y)
                    executed += 1
            except Exception as e:
                print(f"⚠️ [STREAM] Ошибка выполнения действия ({ev_type}): {e}")

        if executed > 0:
            try:
                time.sleep(0.08)
                self.snap_and_send(target_page, "Действие пользователя выполнено")
            except Exception:
                pass

        return executed

    def stop(self):
        """Останавливает стример и отключает сессию."""
        global _active_streamer
        time.sleep(0.3)
        self.is_active = False
        if self.cdp_session:
            try:
                self.cdp_session.detach()
            except Exception:
                pass
            self.cdp_session = None
        if _active_streamer is self:
            _active_streamer = None
