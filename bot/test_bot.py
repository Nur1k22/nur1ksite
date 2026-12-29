import html
import logging
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))

from api import ApiError, Telegram
from backup import backup
from billing import FREE_ATTEMPTS, Billing
from bot import QuizBot, split_message
from ops import AdminAlerts, Outage, RateLimiter, Redact, single_instance
from quiz import Exam, Question, Session
from state import Store
from storyline import load_exams
from ui import KB_ADMIN, KB_CANCEL, KB_CLEAR, KB_START

ROOT = Path(__file__).resolve().parent.parent
EXAMS = load_exams(ROOT / "Tests")
ADMIN = 99
logging.getLogger("quiz").addHandler(logging.NullHandler())
logging.getLogger("quiz").propagate = False


class FakeApi:
    def __init__(self):
        self.calls = []
        self.fail = {}
        self.next_id = 1000
        self.transactions = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise self.fail[method]
        if method in ("sendMessage", "sendInvoice"):
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getStarTransactions":
            return {"transactions": self.transactions}
        return True

    def of(self, method):
        return [p for m, p in self.calls if m == method]

    def texts(self):
        return [p["text"] for m, p in self.calls
                if m in ("sendMessage", "editMessageText") and "text" in p]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.api = FakeApi()
        self.now = 1000.0
        self.message_id = 0
        self.bot = self.make_bot()

    def make_bot(self):
        billing = Billing(self.dir / "payments.db")
        store = Store(self.dir / "state.db", EXAMS)
        self.addCleanup(billing.close)  # закрыть до удаления папки
        self.addCleanup(store.close)
        return QuizBot(self.api, EXAMS, billing, store, [ADMIN], "@help",
                       clock=lambda: self.now)

    def say(self, text, user=1):
        self.now += 1  # чтобы не упираться в антиспам
        self.message_id += 1
        self.bot.handle({"message": {"message_id": self.message_id, "text": text, "from": {"id": user},
                                     "chat": {"id": user, "type": "private"}}})

    def tap(self, data, user=1, message_id=None):
        self.now += 1
        self.bot.handle({"callback_query": {
            "id": "c", "data": data, "from": {"id": user},
            "message": {"message_id": message_id or self.bot.state(user).screen or 1,
                        "chat": {"id": user, "type": "private"}}}})

    def checkout(self, payload, user=1, amount=100, currency="XTR"):
        self.bot.handle({"pre_checkout_query": {
            "id": "q", "from": {"id": user}, "invoice_payload": payload,
            "currency": currency, "total_amount": amount}})
        return self.api.of("answerPreCheckoutQuery")[-1]["ok"]

    def paid(self, payload, charge="charge1", user=1):
        self.bot.handle({"message": {
            "message_id": 3, "from": {"id": user}, "chat": {"id": user, "type": "private"},
            "successful_payment": {"telegram_payment_charge_id": charge, "invoice_payload": payload,
                                   "currency": "XTR", "total_amount": 100}}})

    def buy(self, charge="charge1", user=1):
        self.say("/buy", user)
        payload = self.api.of("sendInvoice")[-1]["payload"]
        self.assertTrue(self.checkout(payload, user))
        self.paid(payload, charge, user)
        return self.bot.billing.unused_codes(user)[-1]

    def activate(self, charge="charge1", user=1):
        self.say(self.buy(charge, user), user)

    def use_trial(self, user=1, keep=0):
        for _ in range(FREE_ATTEMPTS - keep):
            self.bot.billing.spend(user)

    def last(self):
        return self.api.texts()[-1]

    def session(self, user=1):
        return self.bot.state(user).session

    def begin_exam(self, user=1):
        self.tap("go:0", user)
        for value in ("Имя", "Фамилия", "01.12.2026", "7", "<Директор>"):
            self.say(value, user)
        self.tap("begin", user)
        return self.session(user)

    def answer(self, correct=True, user=1):
        s = self.session(user)
        q = s.current
        choice = q.correct if correct else (q.correct + 1) % len(q.options)
        self.tap(f"a:{s.sid}:{s.pos}:{choice}", user)


class TrialTest(Base):
    def test_two_free_attempts_then_paywall(self):
        self.assertEqual(FREE_ATTEMPTS, 2)
        for left in (1, 0):
            session = self.begin_exam()
            self.assertEqual(self.bot.billing.remaining(1), left)
            self.tap(f"abort:{session.sid}")
        self.tap("go:0")
        self.assertIn("закончились", self.last())
        self.assertIsNone(self.bot.state(1).form)

    def test_trial_spent_before_paid(self):
        self.activate()
        self.assertEqual(self.bot.billing.remaining(1), 12)
        self.bot.billing.spend(1)
        self.assertEqual((self.bot.billing.trial_left(1), self.bot.billing.paid_left(1)), (1, 10))

    def test_form_does_not_spend(self):
        self.tap("go:0")
        self.say("Имя")
        self.tap("begin")
        self.tap("home")
        self.assertEqual(self.bot.billing.remaining(1), FREE_ATTEMPTS)


class PaymentTest(Base):
    def setUp(self):
        super().setUp()
        self.use_trial()

    def test_invoice(self):
        self.say("/buy")
        invoice = self.api.of("sendInvoice")[0]
        self.assertEqual((invoice["currency"], invoice["provider_token"], invoice["prices"][0]["amount"]),
                         ("XTR", "", 100))

    def test_pre_checkout_rejects_mismatches(self):
        self.say("/buy")
        payload = self.api.of("sendInvoice")[0]["payload"]
        self.assertFalse(self.checkout(payload, user=2))
        self.assertFalse(self.checkout(payload, amount=1))
        self.assertFalse(self.checkout(payload, currency="USD"))
        self.assertFalse(self.checkout("pack:unknown"))
        self.assertTrue(self.checkout(payload))
        self.paid(payload)
        self.assertFalse(self.checkout(payload))

    def test_password_needed_and_gives_ten_attempts(self):
        code = self.buy()
        self.assertEqual(self.bot.billing.remaining(1), 0)
        self.say(code.lower())
        self.assertEqual(self.bot.billing.remaining(1), 10)
        self.say(code)
        self.assertEqual(self.bot.billing.remaining(1), 10)

    def test_password_is_personal_and_unique(self):
        code = self.buy("a")
        self.use_trial(2)
        self.say(code, user=2)
        self.assertEqual(self.bot.billing.remaining(2), 0)
        self.assertNotEqual(code, self.buy("b"))

    def test_repeated_payment_update_gives_one_password(self):
        self.say("/buy")
        payload = self.api.of("sendInvoice")[0]["payload"]
        self.paid(payload)
        self.paid(payload)
        self.assertEqual(len(self.bot.billing.unused_codes(1)), 1)

    def test_paid_password_survives_failed_delivery_and_restart(self):
        self.say("/buy")
        payload = self.api.of("sendInvoice")[0]["payload"]
        self.api.fail = {"sendMessage": ApiError(400, "fail")}
        with self.assertRaises(ApiError):
            self.paid(payload)
        self.api.fail = {}
        self.bot = self.make_bot()
        self.say("/start")
        self.assertIn(self.bot.billing.unused_codes(1)[0], self.last())

    def test_lock_after_wrong_passwords(self):
        code = self.buy()
        for _ in range(5):
            self.say("AAAA-AAAA")
        self.say(code)
        self.assertEqual(self.bot.billing.remaining(1), 0)
        self.now += 601
        self.say(code)
        self.assertEqual(self.bot.billing.remaining(1), 10)

    def test_review_after_last_attempt(self):
        self.activate()
        for _ in range(9):
            self.bot.billing.spend(1)
        session = self.begin_exam()
        self.assertEqual(self.bot.billing.remaining(1), 0)
        self.answer(correct=False)
        self.now += 31 * 60
        self.bot.expire()
        self.tap(f"rev:{session.sid}:0")
        self.assertIn("Работа над ошибками", self.last())
        self.tap("result")
        self.assertIn("РЕЗУЛЬТАТ", self.last())

    def test_support_and_terms(self):
        self.say("/paysupport")
        self.assertIn("@help", self.last())
        self.say("/terms")
        self.assertIn("100", self.last())


class AdminTest(Base):
    def test_non_admin_cannot_use_panel(self):
        for command in ("/admin", "/grant 1", "/refund 1", "/health"):
            self.say(command)
        self.tap("ad:grant")
        self.say("1")
        self.assertFalse(self.bot.billing.is_granted(1))
        self.assertNotIn("Админ-панель", " ".join(self.api.texts()))

    def test_grant_and_revoke_by_buttons(self):
        self.use_trial()
        self.say(KB_ADMIN, ADMIN)
        self.tap("ad:grant", ADMIN)
        self.say("abc", ADMIN)
        self.say("1", ADMIN)
        self.assertTrue(self.bot.has_access(1))
        self.begin_exam()
        self.say("/revoke 1", ADMIN)
        self.assertTrue(self.bot.billing.is_granted(1))  # только после подтверждения
        self.tap("ad:revokeok:1", ADMIN)
        self.assertFalse(self.bot.billing.is_granted(1))

    def test_malformed_id_is_asked_again(self):
        for wrong in ("²", "9" * 25):
            self.say(f"/grant {wrong}", ADMIN)
            self.assertIn("Нужен числовой ID", self.api.texts()[-1])
        self.assertEqual(self.bot.billing.grants(), [])

    def test_refund_needs_confirmation(self):
        self.use_trial()
        self.activate("ch9")
        self.say("/refund 1", ADMIN)
        payment = self.bot.billing.payments_of(1)[0]
        self.tap(f"ad:pay:{payment['id']}", ADMIN)
        self.assertFalse(self.api.of("refundStarPayment"))
        self.tap(f"ad:payok:{payment['id']}", ADMIN)
        self.assertEqual(self.api.of("refundStarPayment"),
                         [{"user_id": 1, "telegram_payment_charge_id": "ch9"}])
        self.assertEqual(self.bot.billing.remaining(1), 0)

    def test_failed_refund_keeps_access(self):
        self.use_trial()
        self.activate("ch9")
        payment = self.bot.billing.payments_of(1)[0]
        for error in (ApiError(400, "nope"), OSError("timeout")):
            self.api.fail = {"refundStarPayment": error}
            self.tap(f"ad:payok:{payment['id']}", ADMIN)
            self.assertEqual(self.bot.billing.remaining(1), 10)

    def test_reconcile_finds_differences(self):
        self.activate("in-both")
        self.api.transactions = [
            {"id": "in-both", "source": {"type": "user", "user": {"id": 1}}},
            {"id": "lost", "source": {"type": "user", "user": {"id": 5}}},
            {"id": "in-both", "receiver": {"type": "user", "user": {"id": 1}}}]
        self.say("/reconcile", ADMIN)
        self.assertIn("lost", self.last())
        self.assertIn("Возвращено вне бота", self.last())

    def test_health(self):
        self.say("/health", ADMIN)
        self.assertIn("Состояние бота", self.last())


class UiTest(Base):
    def test_user_messages_deleted_and_screen_edited(self):
        self.say("/start")
        self.tap("sec:0")
        self.assertEqual(self.api.of("deleteMessage")[0]["message_id"], 1)
        sends = len(self.api.of("sendMessage"))
        self.begin_exam()
        sends = len(self.api.of("sendMessage"))
        self.answer()
        self.assertEqual(len(self.api.of("sendMessage")), sends)  # всё в одном сообщении

    def test_panel_matches_access(self):
        def keys():
            return [[b["text"] for b in row] for p in self.api.of("sendMessage")
                    if "keyboard" in p.get("reply_markup", {}) for row in p["reply_markup"]["keyboard"]][-3:]

        self.say("/start", ADMIN)
        self.assertIn(KB_ADMIN, keys()[-1])
        self.use_trial()
        self.say("/start")
        self.assertEqual(len(keys()[-1]), 2)

    def test_clear_sweeps_and_resends(self):
        self.message_id = 500
        self.say("/start")
        self.say(KB_CLEAR)
        swept = [i for p in self.api.of("deleteMessages") for i in p["message_ids"]]
        self.assertIn(502, swept)
        self.assertTrue(self.bot.state(1).screen)

    def test_buttons_below_work_during_exam(self):
        session = self.begin_exam()
        self.say(KB_START)
        self.say("привет")
        self.assertIs(self.session(), session)
        self.say(KB_CANCEL)
        self.assertIn("Прервать экзамен?", self.last())
        self.tap(f"abort:{session.sid}")
        self.assertIsNone(self.session())

    def test_screen_goes_below_invoice_and_receipt(self):
        self.use_trial()
        self.say("/start")
        before = self.bot.state(1).screen
        self.activate()
        self.assertGreater(self.bot.state(1).screen, before)
        self.assertEqual(self.api.calls[-1][0], "deleteMessage")  # старый экран убран

    def test_start_replaces_panel_message(self):
        self.say("/start")
        old = self.bot.state(1).panel
        self.say("/start")
        self.assertIn(old, [p["message_id"] for p in self.api.of("deleteMessage")])

    def test_last_attempt_keeps_buttons(self):
        self.use_trial(keep=1)
        self.begin_exam()
        self.answer()
        self.assertEqual(self.bot.state(1).panel_kind, "full")

    def test_rate_limit(self):
        limiter = RateLimiter(events=3, window=10, clock=lambda: self.now)
        self.assertEqual([limiter.allow(1) for _ in range(4)], [True, True, True, False])
        self.now += 10
        self.assertTrue(limiter.allow(1))


class ExamTest(Base):
    def test_exam_settings_match_original(self):
        self.assertEqual(
            [(e.size, e.minutes, e.pass_percent, len(e.questions)) for e in EXAMS.values()],
            [(60, 30, 90, 94), (50, 25, 80, 160), (50, 30, 80, 113), (50, 30, 80, 157), (50, 30, 80, 291)])
        self.assertEqual(len(EXAMS), 5)

    def test_draw_follows_groups(self):
        for exam in EXAMS.values():
            texts = {i: (q.text, frozenset(q.options)) for i, q in exam.questions.items()}
            for _ in range(100):
                drawn = [(q.text, frozenset(q.options)) for q in exam.draw()]
                self.assertEqual(len(drawn), exam.size)
                start = 0
                for take, ids in exam.groups:
                    allowed = {texts[i] for i in ids}
                    self.assertTrue(all(d in allowed for d in drawn[start:start + take]))
                    start += take

    def test_draw_never_repeats_a_slide(self):
        questions = {str(i): Question(str(i), ("a", "b"), 0) for i in range(6)}
        exam = Exam("t", 1, 50, [(3, tuple(questions)), (3, tuple(questions))], questions)
        for _ in range(100):
            self.assertEqual(sorted(q.text for q in exam.draw()), sorted(questions))

    def test_pass_and_fail(self):
        for wrong, phrase in ((6, "Поздравляем"), (7, "не прошли")):
            self.begin_exam()
            for i in range(60):
                self.answer(correct=i >= wrong)
            self.assertIsNone(self.session())
            self.assertIn(phrase, self.last())
            self.assertIn("&lt;Директор&gt;", self.last())

    def test_timer_expiry(self):
        session = self.begin_exam()
        self.answer()
        self.now = session.deadline - 5
        self.assertEqual(self.bot.poll_timeout(), 5)
        self.bot.expire()
        self.assertIsNotNone(self.session())
        self.now = session.deadline
        self.bot.expire()
        self.assertIsNone(self.session())
        self.assertIn("Без ответа: 59", self.last())

    def test_late_answer_is_not_counted(self):
        session = self.begin_exam()
        self.now += 31 * 60
        self.answer()
        self.assertEqual((session.right, session.pos), (0, 0))

    def test_exam_survives_restart(self):
        session = self.begin_exam()
        self.answer()
        screen = self.bot.state(1).screen
        self.bot = self.make_bot()
        restored = self.session()
        self.assertEqual((restored.pos, restored.right, restored.sid, restored.questions),
                         (1, 1, session.sid, session.questions))
        self.assertEqual(self.bot.state(1).screen, screen)
        for _ in range(59):
            self.answer()
        self.assertIn("<b>100%</b>", self.last())

    def test_failed_start_does_not_spend(self):
        self.tap("go:0")
        for value in ("а", "б", "в", "г", "д"):
            self.say(value)
        self.api.fail = {"sendMessage": OSError("нет связи")}  # вопрос шлётся новым сообщением
        with self.assertRaises(OSError):
            self.tap("begin")
        self.assertEqual(self.bot.billing.remaining(1), FREE_ATTEMPTS)
        self.assertIsNone(self.session())

    def test_every_screen_fits_telegram_limit(self):
        for label, exam in EXAMS.items():
            session = Session(label, list(exam.questions.values()), self.now + 60, exam, [])
            for session.pos in range(len(session.questions)):
                self.assertLess(len(self.bot.question_text(session)), 3900)
        parts = split_message(["x" * 1000] * 10)
        self.assertTrue(all(len(p) <= 3900 for p in parts))
        self.assertEqual(sum(p.count("x") for p in parts), 10000)


class CleanupTest(Base):
    def finish_exam(self):
        session = self.begin_exam()
        for i in range(60):
            self.answer(correct=i >= 10)
        return session

    def test_result_and_review_cleared_after_5_minutes(self):
        session = self.finish_exam()
        self.tap(f"rev:{session.sid}:0")
        until = self.bot.state(1).result["until"]
        self.assertEqual(until - self.now, 299)  # нажатие заняло секунду
        self.now = until - 5
        sends = len(self.api.of("sendMessage"))
        self.bot.cleanup()
        self.assertEqual(len(self.api.of("sendMessage")), sends)  # без предупреждений
        self.assertEqual(self.bot.poll_timeout(), 5)
        self.assertIsNotNone(self.bot.state(1).result)
        self.now = until
        self.bot.cleanup()
        self.assertIsNone(self.bot.state(1).result)
        self.assertIn("Выберите раздел", self.last())
        self.assertNotIn("РЕЗУЛЬТАТ", self.last())
        edited = self.api.of("editMessageText")[-1]
        self.assertEqual(edited["message_id"], self.bot.state(1).screen)  # тот же экран, без следов
        self.tap(f"rev:{session.sid}:0")
        self.assertNotIn("Работа над ошибками", self.last())
        self.assertEqual(self.bot.poll_timeout(), 30)

    def test_cleanup_leaves_next_screen_alone(self):
        self.finish_exam()
        self.tap("sec:1")
        calls = len(self.api.calls)
        self.now += 301
        self.bot.cleanup()
        self.assertEqual(len(self.api.calls), calls)
        self.assertIsNone(self.bot.state(1).result)

    def test_cleanup_retries_after_network_error(self):
        self.finish_exam()
        self.now += 301
        self.api.fail = {"editMessageText": OSError("нет связи")}
        self.bot.cleanup()
        self.assertIsNotNone(self.bot.state(1).result)
        self.api.fail = {}
        self.bot.cleanup()
        self.assertIsNone(self.bot.state(1).result)

    def test_cleanup_survives_restart(self):
        self.finish_exam()
        self.bot = self.make_bot()
        self.now += 301
        self.bot.cleanup()
        self.assertIsNone(self.bot.state(1).result)
        self.assertIn("Выберите раздел", self.last())


class CopyProtectionTest(Base):
    def screen_protection(self, user=1):
        """С каким protect_content было отправлено сообщение, которое сейчас на экране."""
        screen, message_id = self.bot.state(user).screen, 1000
        for method, params in self.api.calls:
            if method in ("sendMessage", "sendInvoice"):
                message_id += 1
                if message_id == screen:
                    return params.get("protect_content", False)
        raise AssertionError("экран не найден")

    def test_exam_and_review_are_protected_and_signed(self):
        self.say("/start")
        self.assertFalse(self.screen_protection())
        session = self.begin_exam()
        self.assertTrue(self.screen_protection())
        self.assertIn("ID 1", self.last())
        self.answer(correct=False)
        self.assertTrue(self.screen_protection())
        self.now += 31 * 60
        self.bot.expire()
        self.assertTrue(self.screen_protection())
        self.tap(f"rev:{session.sid}:0")
        self.assertTrue(self.screen_protection())
        self.assertIn("ID 1", self.last())
        self.assertNotIn("protect_content", self.api.of("editMessageText")[-1])

    def test_review_hides_correct_and_unanswered(self):
        session = self.begin_exam()
        first, second = session.questions[:2]
        given = first.options[(first.correct + 1) % len(first.options)]
        self.answer(correct=False)
        self.now += 31 * 60
        self.bot.expire()
        self.tap(f"rev:{session.sid}:0")
        # вся страница: вопрос, свой ответ и подпись — без правильного ответа и второго вопроса
        self.assertEqual(self.last(), "<b>Работа над ошибками</b> · стр. 1/1\n\n"
                         f"1. {html.escape(first.text)}\n❌ {html.escape(given)}"
                         + self.bot.watermark(1))
        self.assertNotIn(html.escape(second.text), self.last())

    def test_waiting_out_the_timer_reveals_nothing(self):
        session = self.begin_exam()
        self.now += 31 * 60
        self.bot.expire()
        self.assertIn("Без ответа: 60", self.last())
        buttons = self.api.of("sendMessage") + self.api.of("editMessageText")
        self.assertNotIn(f"rev:{session.sid}", str(buttons))
        self.tap(f"rev:{session.sid}:0")  # подделанное нажатие тоже ничего не даёт
        self.assertNotIn("Работа над ошибками", self.last())

    def test_password_screen_stays_copyable(self):
        code = self.buy()
        self.begin_exam()
        self.tap(f"abort:{self.session().sid}")
        self.say("/access")
        self.assertIn(code, self.last())
        self.assertFalse(self.screen_protection())


class RegressionTest(Base):
    def test_repeated_tap_redraws_after_failed_send(self):
        session = self.begin_exam()
        data = f"a:{session.sid}:0:{session.current.correct}"
        self.api.fail = {"editMessageText": OSError("нет связи")}
        with self.assertRaises(OSError):
            self.tap(data)
        self.api.fail = {}
        self.tap(data)  # на экране всё ещё первый вопрос
        self.assertIn("2/60", self.last())
        self.assertEqual((session.pos, session.right), (1, 1))

    def unrecorded_payment(self):
        self.use_trial()
        self.say("/buy")
        payload = self.api.of("sendInvoice")[-1]["payload"]
        real = self.bot.billing.record_payment

        def locked(*args):
            raise sqlite3.OperationalError("database is locked")

        self.bot.billing.record_payment = locked
        self.paid(payload)
        self.assertIn("charge1", self.last())
        self.assertIn("пока не выдан", self.last())
        self.bot.retry_payments()  # база всё ещё занята
        self.assertEqual(len(self.bot.billing.deferred()), 1)
        return real

    def test_unrecorded_payment_is_retried(self):
        self.bot.billing.record_payment = self.unrecorded_payment()
        self.bot.retry_payments()
        code = self.bot.billing.unused_codes(1)[0]
        self.assertIn(code, self.last())
        self.assertEqual(self.bot.billing.deferred(), [])
        sent = len(self.api.calls)
        self.bot.retry_payments()
        self.assertEqual(len(self.api.calls), sent)

    def test_unrecorded_payment_survives_restart(self):
        self.unrecorded_payment()
        self.bot = self.make_bot()
        self.bot.retry_payments()
        self.assertEqual(len(self.bot.billing.unused_codes(1)), 1)

    def test_refunded_payment_is_not_retried(self):
        self.unrecorded_payment()
        self.bot.handle({"message": {
            "message_id": 4, "from": {"id": 1}, "chat": {"id": 1, "type": "private"},
            "refunded_payment": {"telegram_payment_charge_id": "charge1"}}})
        self.assertEqual(self.bot.billing.deferred(), [])

    def test_start_waits_for_network(self):
        answers = [OSError("нет сети"), ApiError(502, "bad gateway"), {"username": "b"}]

        def call(method, **params):
            if method == "getMe":
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            raise OSError("нет сети")

        self.api.call = call
        with mock.patch("bot.time.sleep"):
            self.assertEqual(self.bot.connect(), {"username": "b"})
        self.api.call = mock.Mock(side_effect=ApiError(401, "Unauthorized"))
        with self.assertRaises(ApiError):
            self.bot.connect()

    def test_clear_keeps_receipt(self):
        self.message_id = self.api.next_id = 500
        self.use_trial()
        self.buy()
        receipt = self.bot.state(1).receipts[0]
        self.bot = self.make_bot()  # номер чека переживает перезапуск
        self.message_id = 600
        self.say(KB_CLEAR)
        swept = [i for p in self.api.of("deleteMessages") for i in p["message_ids"]]
        self.assertNotIn(receipt, swept)
        self.assertIn(receipt - 1, swept)

    def test_help_has_no_glued_words(self):
        self.say("/help")
        self.assertIn("разбор очищаются", self.last())

    def test_form_accepts_text_shaped_like_password(self):
        self.tap("go:0")
        self.say("Jean-Paul")
        self.assertEqual(self.bot.state(1).form["values"], ["Jean-Paul"])
        self.assertEqual(self.bot.state(1).fails, 0)

    def test_own_password_works_during_form(self):
        code = self.buy()
        self.tap("go:0")
        self.say(code.lower())
        self.assertEqual(self.bot.billing.paid_left(1), 10)


class OutageTest(Base):
    def test_long_outage_is_logged_once_with_growing_pauses(self):
        pauses = []
        outage = Outage(sleep=pauses.append, clock=lambda: self.now)
        with self.assertLogs("quiz", "INFO") as logs:
            for _ in range(500):
                outage.failed("URLError: нет сети")
            outage.recovered()
            outage.recovered()  # без обрыва ничего не пишет
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "INFO"])
        self.assertEqual(pauses[:8], [5, 10, 20, 40, 60, 60, 60, 60])
        self.assertEqual(set(pauses[4:]), {60})

    def test_reminder_every_half_hour_and_flood_wait_respected(self):
        pauses = []
        outage = Outage(sleep=pauses.append, clock=lambda: self.now)
        with self.assertLogs("quiz", "INFO") as logs:
            outage.failed("a", retry_after=120)
            self.now += 1799
            outage.failed("b")
            self.now += 1
            outage.failed("c")
            outage.recovered()
        self.assertEqual(len(logs.records), 3)  # начало, напоминание, конец
        self.assertIn("30 мин", logs.records[1].getMessage())
        self.assertEqual(pauses[0], 120)

    def test_run_loop_survives_outage_without_log_spam(self):
        class Flaky:
            def __init__(self):
                self.polls = 0

            def call(self, method, **params):
                if method == "getMe":
                    return {"username": "t"}
                if method == "getUpdates":
                    self.polls += 1
                    if self.polls <= 40:
                        raise OSError("нет сети")
                    if self.polls == 41:
                        return []
                    raise KeyboardInterrupt
                return True

        self.bot.api = Flaky()
        self.bot.outage.sleep = lambda seconds: None
        with self.assertLogs("quiz", "INFO") as logs:
            with self.assertRaises(KeyboardInterrupt):
                self.bot.run()
        messages = [r.getMessage() for r in logs.records]
        self.assertEqual(sum("Нет связи" in m for m in messages), 1)
        self.assertEqual(sum("восстановлена" in m for m in messages), 1)
        self.assertEqual(len(messages), 3)  # обрыв, восстановление, «запущен»


class OpsTest(Base):
    def test_token_is_redacted(self):
        record = logging.LogRecord("q", logging.ERROR, "", 0, "url /bot123:SECRET/x", None, None)
        self.assertNotIn("123:SECRET", Redact("123:SECRET").format(record))
        alerts = AdminAlerts(clock=lambda: self.now)
        alerts.setFormatter(Redact("123:SECRET"))
        alerts.emit(record)
        self.assertNotIn("123:SECRET", alerts.pop())
        alerts.emit(record)
        self.assertEqual(alerts.pop(), "")  # не чаще раза в 10 минут

    def test_second_instance_refused(self):
        first = single_instance(self.dir / "lock")
        self.addCleanup(first.close)
        self.assertIsNone(single_instance(self.dir / "lock"))

    def test_flood_wait_retried_once(self):
        api, tries, waits = Telegram("t", sleep=lambda s: waits.append(s)), [], []

        def request(method, params):
            tries.append(method)
            if len(tries) == 1:
                raise ApiError(429, "flood", 3)
            return "ok"

        api._request = request
        self.assertEqual(api.call("sendMessage"), "ok")
        self.assertEqual(waits, [3])

    def test_backup_keeps_fourteen_days(self):
        self.begin_exam()
        target = self.dir / "backups"
        for n in range(1, 17):
            copied = backup(self.dir, target, f"2026-11-{n:02d}")
        self.assertEqual(copied, ["payments.db", "state.db"])
        self.assertEqual(len([d for d in target.iterdir() if d.is_dir()]), 14)


if __name__ == "__main__":
    unittest.main()
