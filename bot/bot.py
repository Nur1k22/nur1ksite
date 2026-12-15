"""Телеграм-бот для тестирования. Нужен только Python 3.10+, без сторонних пакетов."""
import html
import logging
import math
import os
import re
import sys
import time
from pathlib import Path

from admin import AdminPanel
from api import ApiError, Telegram
from billing import FREE_ATTEMPTS, PACK_ATTEMPTS, PRICE_STARS, Billing
from ops import AdminAlerts, Outage, RateLimiter, setup_logging, single_instance
from quiz import Session
from state import Store, UserState
from storyline import load_exams
from ui import KEYS, Screen, button

BOT_DIR = Path(__file__).resolve().parent
LETTERS = "АБВГДЕЖЗИК"
# Анкета, как на первом экране оригинального теста
FIELDS = ["Имя", "Фамилия", "Дата (ДД.ММ.ГГГГ)", "Номер ресторана", "ФИО директора ресторана"]
# Дефис обязателен, чтобы ответы анкеты не принимались за пароль
CODE = re.compile(r"[A-Za-z2-9]{4}-[A-Za-z2-9]{4}")
MAX_ATTEMPTS = 5
LOCK_SECONDS = 600
CLEAR_AFTER = 300  # через столько секунд после экзамена результат и разбор исчезают
COMMANDS = [("start", "главное меню"), ("tests", "разделы"), ("access", "мой доступ"),
            ("buy", "купить пароль"), ("cancel", "отменить действие"), ("clear", "очистить чат"),
            ("help", "помощь"), ("terms", "условия"), ("paysupport", "вопросы по оплате"),
            ("id", "мой Telegram ID")]
log = logging.getLogger("quiz")


def split_message(blocks, limit=3900):
    """Склеивает блоки в страницы не длиннее лимита Telegram."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) + 2 > limit:
            messages.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    return messages + [current] if current else messages


class QuizBot(AdminPanel):
    def __init__(self, api, exams, billing, store, admin_ids=(), support="",
                 clock=time.time, alerts=None):
        self.api = api
        self.exams = exams
        self.labels = list(exams)  # порядок разделов
        self.billing = billing
        self.store = store
        self.admin_ids = set(admin_ids)
        self.support = support
        self.clock = clock
        self.alerts = alerts
        self.screen = Screen(api)
        self.limiter = RateLimiter(clock=clock)
        self.users = store.load_all()
        self.started = clock()
        self.outage = Outage(clock=clock)

    # --- доступ -------------------------------------------------------------
    def state(self, user_id):
        return self.users.setdefault(user_id, UserState())

    def unlimited(self, user_id):
        return user_id in self.admin_ids or self.billing.is_granted(user_id)

    def has_access(self, user_id):
        return self.unlimited(user_id) or self.billing.remaining(user_id) > 0

    def balance_line(self, user_id):
        if self.unlimited(user_id):
            return "Доступ без ограничений."
        trial, paid = self.billing.trial_left(user_id), self.billing.paid_left(user_id)
        parts = []
        if trial:
            parts.append(f"бесплатных: {trial} из {FREE_ATTEMPTS}")
        if paid or not trial:
            parts.append(f"купленных: {paid}")
        return "Попытки экзамена — " + ", ".join(parts) + "."

    # --- вывод --------------------------------------------------------------
    def show(self, user_id, text, keyboard=None, fresh=False, view="", protect=False,
             copyable=False):
        """В личном чате chat_id равен user_id."""
        state = self.state(user_id)
        # идущий экзамен на последней попытке не должен менять кнопки внизу
        kind = ("admin" if user_id in self.admin_ids
                else "full" if state.session or self.has_access(user_id) else "basic")
        moved = self.screen.panel(state, user_id, kind)
        self.screen.show(state, user_id, text, keyboard, fresh or moved or state.stale,
                         protect, copyable)
        state.stale, state.view = False, view

    @staticmethod
    def watermark(user_id):
        """Подпись на экранах с вопросами: по фото видно, чей это экран."""
        return f"\n\n<i>🔒 Копирование запрещено · ID {user_id}</i>"

    def home(self, user_id, notice="", fresh=False):
        if not self.has_access(user_id):
            return self.paywall(user_id, notice, fresh)
        keyboard = [[button(f"{label} · {self.exams[label].size} вопросов", f"sec:{i}")]
                    for i, label in enumerate(self.labels)]
        if not self.unlimited(user_id):
            keyboard.append([button(f"⭐ Купить ещё {PACK_ATTEMPTS} попыток", "buy")])
        head = f"{notice}\n\n" if notice else ""
        self.show(user_id, f"{head}{self.balance_line(user_id)}\nВыберите раздел:", keyboard, fresh)

    def paywall(self, user_id, notice="", fresh=False):
        text = (f"🔒 Бесплатные попытки закончились.\n"
                f"Пароль на {PACK_ATTEMPTS} попыток экзамена стоит {PRICE_STARS} ⭐ "
                "и привязан к вашему аккаунту.\nУсловия: /terms · Вопросы по оплате: /paysupport")
        codes = self.billing.unused_codes(user_id)
        if codes:
            text += "\n\nУ вас есть оплаченный пароль, отправьте его сообщением:\n"
            text += "\n".join(f"<code>{c}</code>" for c in codes)
        if notice:
            text = f"{notice}\n\n{text}"
        self.show(user_id, text, [[button(f"⭐ Купить пароль за {PRICE_STARS}", "buy")]], fresh,
                  copyable=bool(codes))

    def access_screen(self, user_id):
        text = f"<b>💳 Мой доступ</b>\n{self.balance_line(user_id)}\nВаш ID: <code>{user_id}</code>"
        codes = self.billing.unused_codes(user_id)
        if codes:
            text += "\n\nНеиспользованные пароли (отправьте сообщением):\n"
            text += "\n".join(f"<code>{c}</code>" for c in codes)
        keyboard = [[button("◀ В меню", "home")]]
        if not self.unlimited(user_id):
            keyboard.insert(0, [button(f"⭐ Купить пароль за {PRICE_STARS}", "buy")])
        self.show(user_id, text, keyboard, copyable=True)

    def info(self, user_id, text):
        self.show(user_id, text, [[button("◀ В меню", "home")]], copyable="<code>" in text)

    def help(self, user_id):
        self.info(user_id, "<b>ℹ Помощь</b>\n"
                  "🎓 Экзамен — как оригинальный тест: анкета, таймер, проходной балл.\n"
                  "После экзамена есть работа над ошибками: ваши неверные ответы без "
                  "правильных. Через 5 минут результат и разбор очищаются.\n"
                  "Вопросы защищены от пересылки и копирования.\n\n"
                  f"Бесплатных попыток экзамена: {FREE_ATTEMPTS}. Дальше "
                  f"{PRICE_STARS} ⭐ за {PACK_ATTEMPTS} попыток.\n\n"
                  + "\n".join(f"/{name} — {about}" for name, about in COMMANDS))

    def terms(self, user_id):
        self.info(user_id, f"<b>Условия</b>\nБесплатных попыток экзамена: {FREE_ATTEMPTS}. Дальше "
                  f"{PRICE_STARS} ⭐ — личный пароль на {PACK_ATTEMPTS} попыток. Попытка списывается "
                  "при нажатии «Начать», в том числе если экзамен потом прерван. Результат и разбор "
                  "ошибок доступны 5 минут после экзамена; правильные ответы не показываются.\n"
                  "Копировать, пересылать и публиковать вопросы запрещено.\n"
                  "По вопросам оплаты и возврата: /paysupport")

    def pay_support(self, user_id):
        contact = html.escape(self.support) if self.support else "администратору бота"
        self.info(user_id, f"По вопросам оплаты напишите: {contact}\n"
                  f"Укажите ID платежа и ваш ID: <code>{user_id}</code>")

    # --- оплата и пароли ----------------------------------------------------
    def invoice(self, user_id):
        self.api.call(
            "sendInvoice", chat_id=user_id,
            title=f"Пароль: {PACK_ATTEMPTS} попыток",
            description=f"Личный пароль на {PACK_ATTEMPTS} попыток экзамена в этом боте.",
            payload=self.billing.create_order(user_id),
            provider_token="", currency="XTR",
            prices=[{"label": f"{PACK_ATTEMPTS} попыток", "amount": PRICE_STARS}])
        self.state(user_id).stale = True

    def on_pre_checkout(self, query):
        """Telegram ждёт ответ не дольше 10 секунд."""
        ok = self.billing.can_pay(query["invoice_payload"], query["from"]["id"],
                                  query["currency"], query["total_amount"])
        params = {"pre_checkout_query_id": query["id"], "ok": ok}
        if not ok:
            params["error_message"] = "Счёт устарел. Отправьте /buy и оплатите новый."
        self.api.call("answerPreCheckoutQuery", **params)

    def on_payment(self, user_id, payment):
        charge_id = payment["telegram_payment_charge_id"]
        log.info("ОПЛАТА: user=%s amount=%s charge=%s", user_id, payment["total_amount"], charge_id)
        order = (charge_id, payment["invoice_payload"], user_id,
                 payment["currency"], payment["total_amount"])
        try:
            code = self.billing.record_payment(*order)
        except ValueError:  # не та сумма или валюта: повтор не поможет
            log.exception("ПЛАТЁЖ НЕ ЗАПИСАН, нужна ручная сверка: user=%s charge=%s", user_id, charge_id)
            self.receipt(user_id, charge_id, "⚠ Оплата получена, но пароль не выдан. "
                                             "Напишите в поддержку: /paysupport")
        except Exception:
            log.exception("ПЛАТЁЖ НЕ ЗАПИСАН, повторю позже: user=%s charge=%s", user_id, charge_id)
            self.billing.defer(*order)
            self.receipt(user_id, charge_id, "⚠ Оплата получена, но пароль пока не выдан. Бот повторит "
                                             "сам и пришлёт его сюда. Если не придёт за час: /paysupport")
        else:
            self.password_receipt(user_id, charge_id, code)

    def password_receipt(self, user_id, charge_id, code):
        self.receipt(user_id, charge_id, f"✅ Оплата получена. Ваш пароль:\n<code>{code}</code>\n\n"
                     f"Отправьте его сообщением, чтобы открыть {PACK_ATTEMPTS} попыток.")

    def receipt(self, user_id, charge_id, text):
        """Чек — отдельное сообщение: его не затирают следующие экраны и «Очистка»."""
        state = self.state(user_id)
        state.stale = True
        sent = self.api.call("sendMessage", chat_id=user_id, parse_mode="HTML",
                             text=f"{text}\nID платежа: <code>{html.escape(charge_id)}</code>")
        state.receipts.append(sent["message_id"])

    def retry_payments(self):
        """Дозаписывает оплаты, которые не удалось записать сразу."""
        for order in self.billing.deferred():
            charge_id, user_id = order[0], order[2]
            try:
                code = self.billing.record_payment(*order)
            except Exception as e:
                log.warning("Платёж всё ещё не записан: charge=%s: %s", charge_id, e)
                continue
            self.billing.forget(charge_id)
            log.info("Отложенный платёж записан: user=%s charge=%s", user_id, charge_id)
            try:
                self.password_receipt(user_id, charge_id, code)
            except (ApiError, OSError) as e:  # пароль всё равно виден в «Доступе»
                log.warning("Не удалось отправить пароль: %s", e)
            self.store.save(user_id, self.state(user_id))

    def try_code(self, user_id, code):
        state = self.state(user_id)
        if self.clock() < state.locked_until:
            return self.info(user_id, "Слишком много неверных паролей. Попробуйте через 10 минут.")
        if self.billing.activate(user_id, code):
            state.fails = 0
            return self.home(user_id, "✅ Пароль принят.")
        state.fails += 1
        if state.fails >= MAX_ATTEMPTS:
            state.fails, state.locked_until = 0, self.clock() + LOCK_SECONDS
        self.info(user_id, "❌ Пароль не подходит: он неверный, уже использован "
                           "или куплен другим пользователем.")

    # --- разделы и анкета ---------------------------------------------------
    def section(self, user_id, index):
        label = self.labels[index]
        exam = self.exams[label]
        self.show(user_id, f"<b>{html.escape(label)}</b>\n"
                  f"Экзамен: {exam.size} вопросов, {exam.minutes} минут, проходной балл {exam.pass_percent}%.",
                  [[button("🎓 Экзамен", f"go:{index}")], [button("◀ Разделы", "home")]])

    def ask_field(self, user_id):
        form = self.state(user_id).form
        number = len(form["values"])
        self.show(user_id, f"Анкета {number + 1}/{len(FIELDS)}\nВведите: <b>{FIELDS[number]}</b>",
                  [[button("✖ Отмена", "home")]])

    def fill_form(self, user_id, text):
        form = self.state(user_id).form
        if len(form["values"]) < len(FIELDS):
            form["values"].append(text[:100])
        if len(form["values"]) < len(FIELDS):
            self.ask_field(user_id)
        else:
            self.intro(user_id)

    def intro(self, user_id):
        exam = self.exams[self.labels[self.state(user_id).form["index"]]]
        cost = "" if self.unlimited(user_id) else f"\nБудет списана 1 попытка. {self.balance_line(user_id)}"
        self.show(user_id, f"<b>{html.escape(exam.title)}</b>\n"
                  f"На тестирование вам дается {exam.minutes} минут.\n"
                  f"Вопросов: {exam.size}. На каждый — одна попытка.{cost}",
                  [[button("▶️ Начать", "begin")], [button("✖ Отмена", "home")]])

    def begin_exam(self, user_id):
        state = self.state(user_id)
        if not state.form or len(state.form["values"]) < len(FIELDS):
            return "Выберите экзамен заново: /start"
        label = self.labels[state.form["index"]]
        session = Session.start(label, self.exams[label], state.form["values"], self.clock())
        state.session = session
        try:
            self.question(user_id)
        except Exception:
            state.session = None
            raise
        # Списываем только после того, как первый вопрос показан
        state.form = None
        if not self.unlimited(user_id):
            self.billing.spend(user_id)

    # --- вопросы и результат ------------------------------------------------
    def question_text(self, session):
        q = session.current
        left = max(0, int(session.deadline - self.clock()))
        header = (f"{html.escape(session.label)} · {session.pos + 1}/{len(session.questions)}"
                  f" · ⏱ {left // 60}:{left % 60:02d}")
        lines = [f"<i>{header}</i>", f"<b>{html.escape(q.text)}</b>", ""]
        lines += [f"{LETTERS[i]}) {html.escape(o)}" for i, o in enumerate(q.options)]
        return "\n".join(lines)

    def question(self, user_id, fresh=False):
        session = self.state(user_id).session
        prefix = f"a:{session.sid}:{session.pos}:"
        row = [button(LETTERS[i], prefix + str(i)) for i in range(len(session.current.options))]
        self.show(user_id, self.question_text(session) + self.watermark(user_id),
                  [row, [button("⏹ Прервать", f"stop:{session.sid}")]], fresh, protect=True)

    def confirm_abort(self, user_id):
        sid = self.state(user_id).session.sid
        self.show(user_id, "Прервать экзамен? Результата не будет, попытка не вернётся.",
                  [[button("Да, прервать", f"abort:{sid}")],
                   [button("Продолжить экзамен", f"cont:{sid}")]], protect=True)

    def accept(self, user_id, choice):
        session = self.state(user_id).session
        session.answer(choice)
        if session.done:
            self.finish(user_id)
        else:
            self.question(user_id)

    def finish(self, user_id, fresh=False):
        """Показывает результат. Экзамен закрывается только после успешной отправки."""
        state = self.state(user_id)
        self.exam_result(user_id, state.session, fresh)
        state.session = None

    def exam_result(self, user_id, session, fresh):
        rules, total = session.rules, len(session.questions)
        passed = session.right * 100 >= rules.pass_percent * total
        name, surname, date, restaurant, director = (html.escape(v) for v in session.person)
        lines = [f"<b>РЕЗУЛЬТАТ — {html.escape(rules.title)}</b>",
                 f"Фамилия, имя: {surname} {name}",
                 f"Дата: {date}",
                 f"Ресторан: {restaurant}",
                 f"ФИО директора ресторана: {director}",
                 "",
                 f"Вы набрали: <b>{session.right * 100 // total}%</b> ({session.right} из {total})",
                 f"Необходимо: {rules.pass_percent}%",
                 "✅ Поздравляем, вы прошли тестирование" if passed
                 else "❌ К сожалению, вы не прошли тестирование"]
        if not session.done:
            lines.append(f"⏰ Время вышло. Без ответа: {total - session.pos}.")
        if rules.note:
            lines += ["", html.escape(rules.note)]
        # Без правильных ответов и без неотвеченных вопросов: иначе из разбора собирают шпаргалку
        blocks = [f"{n}. {html.escape(q.text)}\n❌ {html.escape(q.options[choice])}"
                  for n, (q, choice) in enumerate(session.mistakes, 1)]
        self.state(user_id).result = {"sid": session.sid, "text": "\n".join(lines),
                                      "pages": split_message(blocks, 3500),
                                      "until": self.clock() + CLEAR_AFTER}
        self.result_screen(user_id, fresh)

    def result_screen(self, user_id, fresh=False):
        result = self.state(user_id).result
        keyboard = [[button("◀ Разделы", "home")]]
        if result["pages"]:
            keyboard.insert(0, [button("📚 Работа над ошибками", f"rev:{result['sid']}:0")])
        self.show(user_id, result["text"], keyboard, fresh, view="result", protect=True)

    def review(self, user_id, page):
        result = self.state(user_id).result
        pages = result["pages"]
        page = max(0, min(page, len(pages) - 1))
        nav = []
        if page > 0:
            nav.append(button("◀", f"rev:{result['sid']}:{page - 1}"))
        if page < len(pages) - 1:
            nav.append(button("▶", f"rev:{result['sid']}:{page + 1}"))
        keyboard = ([nav] if nav else []) + [[button("К результату", "result")],
                                             [button("◀ Разделы", "home")]]
        self.show(user_id, f"<b>Работа над ошибками</b> · стр. {page + 1}/{len(pages)}\n\n{pages[page]}"
                  + self.watermark(user_id), keyboard, view="result", protect=True)

    # --- таймер -------------------------------------------------------------
    def over(self, session):
        return bool(session) and (session.done or self.clock() >= session.deadline)

    def result_gone(self, result):
        return not result or self.clock() >= result.get("until", 0)

    def cleanup(self):
        """Убирает результат и разбор через CLEAR_AFTER секунд после экзамена."""
        for user_id, state in list(self.users.items()):
            if not state.result or not self.result_gone(state.result):
                continue
            try:
                if state.view == "result":  # если человек уже ушёл дальше, экран не трогаем
                    self.home(user_id)
            except ApiError as e:
                log.warning("Не удалось очистить результат: %s", e)
                if e.code not in (400, 403):
                    continue
            except OSError as e:
                log.warning("Не удалось очистить результат: %s", e)
                continue
            state.result = None
            self.store.save(user_id, state)

    def expire(self):
        """Завершает экзамены, у которых вышло время."""
        for user_id, state in list(self.users.items()):
            if not self.over(state.session):
                continue
            try:
                self.finish(user_id, fresh=True)
            except ApiError as e:
                log.warning("Не удалось отправить результат: %s", e)
                if e.code in (400, 403):  # пользователь заблокировал бота
                    state.session = None
            except OSError as e:
                log.warning("Не удалось отправить результат: %s", e)
                continue
            except Exception:  # ошибка в одном тесте не должна останавливать приём сообщений
                log.exception("Не удалось завершить экзамен user=%s", user_id)
                state.session = None
            self.store.save(user_id, state)

    def poll_timeout(self):
        """Ждём обновления не дольше, чем до ближайшего конца экзамена или очистки."""
        times = [s.session.deadline for s in self.users.values() if s.session]
        times += [s.result.get("until", 0) for s in self.users.values() if s.result]
        return max(1, min(30, math.ceil(min(times) - self.clock()))) if times else 30

    # --- входящие события ---------------------------------------------------
    def handle(self, update):
        if "pre_checkout_query" in update:
            return self.on_pre_checkout(update["pre_checkout_query"])
        event = update.get("message") or update.get("callback_query")
        if not event or "from" not in event:
            return
        user_id = event["from"]["id"]
        message = update.get("message") or event.get("message")
        if not message or message["chat"]["type"] != "private":
            return
        try:
            if "message" in update:
                self.on_message(user_id, message)
            else:
                self.on_callback(user_id, event)
        finally:
            if user_id in self.users:
                self.store.save(user_id, self.users[user_id])

    def on_message(self, user_id, message):
        # Платежи не ограничиваются антиспамом: деньги уже списаны
        if "successful_payment" in message:
            return self.on_payment(user_id, message["successful_payment"])
        if "refunded_payment" in message:
            charge_id = message["refunded_payment"]["telegram_payment_charge_id"]
            self.billing.forget(charge_id)  # возвращённую оплату дозаписывать не нужно
            return self.billing.mark_refunded(charge_id)
        if not self.limiter.allow(user_id) or "text" not in message:
            return
        text = message["text"].strip()
        command, _, argument = KEYS.get(text, text).partition(" ")
        command = command.split("@")[0]
        argument = "" if text in KEYS else argument.strip()
        state = self.state(user_id)
        message_id = message["message_id"]
        if command == "/clear":
            self.screen.sweep(state, user_id, message_id)
        else:
            self.screen.delete(user_id, message_id)  # в чате остаётся только экран бота
        self.on_text(user_id, state, text, command, argument)

    def on_text(self, user_id, state, text, command, argument):
        # «Старт» и «Очистка» присылают экран и кнопки заново
        fresh = command in ("/start", "/clear")
        if command == "/start":
            state.panel_kind = ""  # прислать кнопки заново, старое сообщение удалится
        if state.session:
            if self.over(state.session):
                return self.finish(user_id, fresh=True)
            if command == "/cancel":
                return self.confirm_abort(user_id)
            return self.question(user_id, fresh)  # экзамен идёт

        waiting_for, state.ask = state.ask, ""
        if user_id in self.admin_ids and self.admin_command(user_id, command, argument):
            return
        simple = {"/help": self.help, "/terms": self.terms, "/paysupport": self.pay_support,
                  "/access": self.access_screen, "/buy": self.invoice,
                  "/id": lambda uid: self.info(uid, f"Ваш ID: <code>{uid}</code>")}
        if command in simple:
            state.form = None
            return simple[command](user_id)
        if waiting_for and user_id in self.admin_ids and not command.startswith("/"):
            return self.admin_id_entered(user_id, waiting_for, text)
        filling = bool(state.form) and not command.startswith("/") and self.has_access(user_id)
        # Двойное имя вроде Jean-Paul похоже на пароль: в анкете паролем считается только свой
        asked = filling and len(state.form["values"]) < len(FIELDS)
        if CODE.fullmatch(text) and (not asked or text.upper() in self.billing.unused_codes(user_id)):
            state.form = None
            return self.try_code(user_id, text)
        if filling:
            return self.fill_form(user_id, text)
        state.form = None
        self.home(user_id, fresh=fresh)

    def on_callback(self, user_id, callback):
        toast = ""
        try:
            if not self.limiter.allow(user_id):
                toast = "Слишком часто. Подождите несколько секунд."
                return
            state = self.state(user_id)
            pressed = callback["message"]["message_id"]
            if pressed != state.screen:  # кнопка старого сообщения: оно становится экраном
                if state.screen:
                    self.screen.delete(user_id, state.screen)
                state.screen = pressed
                state.protected = False  # неизвестно, защищено ли оно — вопрос пришлём заново
            state.stale = False  # человек смотрит на это сообщение — редактируем его
            toast = self.route(user_id, callback.get("data", "")) or ""
        finally:
            try:
                self.api.call("answerCallbackQuery", callback_query_id=callback["id"], text=toast)
            except ApiError:
                pass  # запрос устарел, пока бот был выключен

    def route(self, user_id, data):
        action, *args = data.split(":")
        state = self.state(user_id)
        state.ask = ""
        if self.over(state.session):
            self.finish(user_id)
            if action in ("a", "stop", "abort", "cont"):
                return "Экзамен завершён"
        session = state.session

        if action == "ad":
            if user_id not in self.admin_ids:
                return "Только для администратора"
            return self.admin_button(user_id, args)
        if action in ("home", "sec", "go", "begin", "buy", "result", "rev") and session:
            return "Сначала закончите или прервите экзамен"
        if action == "buy":
            return self.invoice(user_id)
        if action in ("rev", "result"):  # разбор доступен и после последней попытки
            if self.result_gone(state.result) or (action == "rev" and (
                    state.result["sid"] != args[0] or not state.result["pages"])):
                return "Разбор уже недоступен"
            return self.review(user_id, int(args[1])) if action == "rev" else self.result_screen(user_id)
        if action in ("home", "sec", "go", "begin"):
            if action == "home":
                state.form = None
                return self.home(user_id)
            if not self.has_access(user_id):
                state.form = None
                return self.paywall(user_id)
            if action == "sec":
                state.form = None
                return self.section(user_id, int(args[0]))
            if action == "begin":
                return self.begin_exam(user_id)
            state.form = {"index": int(args[0]), "values": []}
            return self.ask_field(user_id)

        if not session or session.sid != args[0]:
            return "Этот экзамен уже закрыт. Нажмите «Старт»"
        if action == "stop":
            self.confirm_abort(user_id)
        elif action == "abort":
            state.session = None
            self.info(user_id, "Экзамен прерван.")
        elif action == "cont":
            self.question(user_id)
        elif action == "a":
            if int(args[1]) != session.pos:  # повторное нажатие
                self.question(user_id)  # прошлая отправка могла не дойти — на экране старый вопрос
                return "Ответ уже принят"
            self.accept(user_id, int(args[2]))

    # --- основной цикл ------------------------------------------------------
    def send_alerts(self):
        text = self.alerts.pop() if self.alerts else ""
        for admin_id in self.admin_ids if text else ():
            try:
                self.api.call("sendMessage", chat_id=admin_id, text=text)
            except (ApiError, OSError) as e:
                log.warning("Не удалось уведомить администратора: %s", e)

    def connect(self):
        """Ждёт связи с Telegram: при входе в Windows сеть может появиться не сразу."""
        while True:
            try:
                me = self.api.call("getMe")
                self.outage.recovered()
                return me
            except ApiError as e:
                if e.code in (401, 404):  # неверный токен
                    raise
                self.outage.failed(e, e.retry_after)
            except Exception as e:
                self.outage.failed(f"{type(e).__name__}: {e}")

    def run(self):
        me = self.connect()
        try:
            self.api.call("setMyCommands",
                          commands=[{"command": c, "description": d} for c, d in COMMANDS])
        except (ApiError, OSError) as e:
            log.warning("Не удалось задать список команд: %s", e)
        log.info("Бот @%s запущен. Остановить: Ctrl+C", me["username"])
        offset = 0
        while True:
            try:
                self.retry_payments()
                self.expire()
                self.cleanup()
                self.send_alerts()
                updates = self.api.call(
                    "getUpdates", offset=offset, timeout=self.poll_timeout(),
                    allowed_updates=["message", "callback_query", "pre_checkout_query"])
            except ApiError as e:
                if e.code in (401, 404):
                    raise
                self.outage.failed(e, e.retry_after)
                continue
            except Exception as e:  # обрыв связи и т.п.
                self.outage.failed(f"{type(e).__name__}: {e}")
                continue
            self.outage.recovered()
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.handle(update)
                except (ApiError, OSError) as e:
                    log.warning("Не удалось ответить: %s", e)
                except Exception:  # один сбой не должен останавливать бота
                    log.exception("Ошибка обработки")


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream:  # под pythonw консоли нет
            stream.reconfigure(errors="replace")
    load_env(BOT_DIR / ".env")
    token = os.environ.get("BOT_TOKEN", "")
    alerts = AdminAlerts()
    setup_logging(BOT_DIR / "bot.log", token, alerts)
    lock = single_instance(BOT_DIR / "bot.lock")
    if not lock:  # вторая копия получала бы 409 Conflict
        sys.exit("Бот уже запущен.")
    try:
        admins = [int(x) for x in os.environ.get("ALLOWED_IDS", "").replace(" ", "").split(",") if x]
        support = os.environ.get("SUPPORT_CONTACT", "")
        if not token:
            raise SystemExit("Не задан BOT_TOKEN. Создайте файл bot/.env по образцу bot/.env.example")
        if not support:
            log.warning("Не задан SUPPORT_CONTACT — покупателям некуда писать по оплате (/paysupport).")
        tests_dir = BOT_DIR.parent / "Tests"
        if not tests_dir.is_dir():
            raise SystemExit("Не найдена папка Tests/ с оригинальными тестами — из неё берутся экзамены")
        exams = load_exams(tests_dir)
        bot = QuizBot(Telegram(token), exams,
                      Billing(BOT_DIR / "payments.db"), Store(BOT_DIR / "state.db", exams),
                      admins, support, alerts=alerts)
        bot.run()
    except KeyboardInterrupt:
        log.info("Остановлен.")
    except ApiError as e:
        log.critical("Telegram отклонил токен (%s). Проверьте BOT_TOKEN.", e)
        sys.exit(1)
    except SystemExit as e:
        log.critical("%s", e)
        raise
    except Exception:
        log.exception("Бот остановился из-за ошибки")
        sys.exit(1)


if __name__ == "__main__":
    main()
