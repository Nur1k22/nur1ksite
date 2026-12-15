"""Служебное: лог с ротацией, уведомления об ошибках, антиспам, одна копия бота."""
import logging
import sys
import time
from collections import deque
from logging.handlers import RotatingFileHandler

log = logging.getLogger("quiz")


class Outage:
    """Обрыв связи с Telegram: в лог идёт начало и конец, а не каждая попытка.

    Пауза между попытками растёт с 5 секунд до минуты (retry_after от Telegram может быть больше).
    """
    FIRST, LIMIT, REMIND = 5, 60, 1800

    def __init__(self, sleep=None, clock=time.time):
        self.sleep = sleep or (lambda seconds: time.sleep(seconds))  # time.sleep можно подменить
        self.clock = clock
        self.failures = 0
        self.since = self.reminded = 0.0

    def failed(self, reason, retry_after=0):
        now = self.clock()
        reason = str(reason)[:200]
        if not self.failures:
            self.since = self.reminded = now
            log.warning("Нет связи с Telegram: %s. Пробую снова, паузу увеличу до минуты.", reason)
        elif now - self.reminded >= self.REMIND:
            self.reminded = now
            log.warning("Связи с Telegram всё ещё нет: %d мин (%s)", (now - self.since) // 60, reason)
        self.failures += 1
        pause = min(self.LIMIT, self.FIRST * 2 ** min(self.failures - 1, 6))
        self.sleep(max(retry_after, pause))

    def recovered(self):
        if self.failures:
            log.info("Связь с Telegram восстановлена: не было %d мин, попыток %d",
                     (self.clock() - self.since) // 60, self.failures)
            self.failures = 0


class Redact(logging.Formatter):
    """Токен не должен попасть ни в лог, ни в уведомления."""

    def __init__(self, token, fmt="%(asctime)s %(levelname)s %(message)s"):
        super().__init__(fmt)
        self.token = token

    def format(self, record):
        text = super().format(record)
        return text.replace(self.token, "<токен>") if self.token else text


class AdminAlerts(logging.Handler):
    """Копит ошибки; pop() отдаёт сводку не чаще раза в interval секунд."""

    def __init__(self, interval=600, clock=time.monotonic):
        super().__init__(logging.ERROR)
        self.interval = interval
        self.clock = clock
        self.sent_at = -interval
        self.count = 0
        self.last = ""

    def emit(self, record):
        self.count += 1
        # без трассировки: сообщение и тип исключения
        self.last = record.getMessage()
        token = getattr(self.formatter, "token", "")
        if token:
            self.last = self.last.replace(token, "<токен>")
        if record.exc_info:
            self.last += f" ({record.exc_info[0].__name__})"

    def pop(self):
        if not self.count or self.clock() - self.sent_at < self.interval:
            return ""
        text = f"⚠ Ошибок в боте: {self.count}. Последняя: {self.last[:500]}\nПодробности — в bot/bot.log"
        self.count, self.sent_at = 0, self.clock()
        return text


def setup_logging(path, token, alerts=None):
    logger = logging.getLogger("quiz")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = Redact(token)
    handlers = [RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8")]
    if sys.stderr:
        handlers.append(logging.StreamHandler())
    if alerts:
        handlers.append(alerts)
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


class RateLimiter:
    def __init__(self, events=20, window=10, clock=time.time):
        self.events, self.window, self.clock = events, window, clock
        self.seen = {}

    def allow(self, user_id):
        now = self.clock()
        times = self.seen.setdefault(user_id, deque())
        while times and now - times[0] >= self.window:
            times.popleft()
        if len(times) >= self.events:
            return False
        times.append(now)
        return True


def single_instance(path):
    """Блокирует файл на всё время работы. None — копия уже запущена."""
    handle = open(path, "a+")
    handle.seek(0)
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
