"""User notifications (Pushover + Telegram), delivered off the caller's thread.

notify() enqueues and returns immediately so a slow notification service can
never stall the control cycle; one daemon worker preserves delivery order.
"""
import html
import queue
import re
import threading
import time

import requests

from reporting.logger import log

# Only real tags: "< 35%" or "a < b" in a message must survive.
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?>")


def strip_html(text: str) -> str:
    """Removes HTML tags, for plain-text fallbacks of Telegram-formatted messages."""
    return html.unescape(_HTML_TAG_RE.sub("", text))


_queue: queue.Queue = queue.Queue(maxsize=200)
_worker_lock = threading.Lock()
_worker_started = False


def _worker():
    while True:
        message, extra = _queue.get()
        try:
            _deliver(message, **extra)
        except Exception as e:
            log.warning(f"Notification delivery failed: {e}")
        finally:
            _queue.task_done()


def _ensure_worker():
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_worker, daemon=True, name="Notifier").start()
            _worker_started = True


def notify(message: str, buttons: list[tuple[str, str]] = None):
    """Queues a notification for background delivery; never blocks the caller.

    `buttons` is an optional row of Telegram buttons, as (label, callback data).
    """
    _ensure_worker()
    try:
        _queue.put_nowait((message, {"buttons": buttons} if buttons else {}))
    except queue.Full:
        log.warning("Notification queue is full — dropping a message")


def notify_flush(timeout: float = 5.0):
    """Best-effort wait for queued notifications to finish delivering."""
    deadline = time.monotonic() + timeout
    while _queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.05)


def _deliver(message: str, buttons: list[tuple[str, str]] = None):
    from core import config
    keyboard = {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}} \
        if buttons else {}
    # 1. Pushover Notifications (if configured)
    if config.PUSHOVER_USER_KEY and config.PUSHOVER_API_TOKEN:
        try:
            plain_msg = strip_html(message)
            requests.post(
                "https://api.pushover.net/1/messages.json",
                data={
                    "token": config.PUSHOVER_API_TOKEN,
                    "user": config.PUSHOVER_USER_KEY,
                    "message": plain_msg,
                    "title": "⚡ EV Charger"
                },
                timeout=10,
            )
        except Exception as e:
            log.warning(f"Pushover failed: {e}")

    # 2. Telegram Bot Notifications (if configured)
    if config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_ALLOWED_USER_ID:
        url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
        try:
            r = requests.post(
                url,
                json={
                    "chat_id": config.TELEGRAM_ALLOWED_USER_ID,
                    "text": message,
                    "parse_mode": "HTML",
                    **keyboard,
                },
                timeout=10,
            )
            r.raise_for_status()
        except Exception as e:
            log.warning(f"Telegram HTML notify failed ({e}). Falling back to plain text...")
            try:
                plain_text = strip_html(message)
                r_fallback = requests.post(
                    url,
                    json={
                        "chat_id": config.TELEGRAM_ALLOWED_USER_ID,
                        "text": plain_text,
                        **keyboard,
                    },
                    timeout=10,
                )
                r_fallback.raise_for_status()
            except Exception as e2:
                log.warning(f"Telegram notify failed completely: {e2}")
