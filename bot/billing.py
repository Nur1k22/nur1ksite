"""Платежи, личные пароли, попытки и выданные доступы. Хранится в SQLite."""
import json
import logging
import secrets
import sqlite3
import time
from pathlib import Path

PRICE_STARS = 100
PACK_ATTEMPTS = 10
FREE_ATTEMPTS = 2  # на пробу; больше — и по бесплатным можно переписать всю базу
# Без похожих знаков: 0/O, 1/I
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_code():
    part = lambda: "".join(secrets.choice(ALPHABET) for _ in range(4))
    return f"{part()}-{part()}"


class Billing:
    def __init__(self, path):
        # оплаты, не записанные в базу: отдельный файл, потому что база могла быть недоступна
        self.pending_path = Path(path).with_name("pending_payments.json")
        self.pending = (json.loads(self.pending_path.read_text(encoding="utf-8"))
                        if self.pending_path.exists() else {})
        self.db = sqlite3.connect(str(path), timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    payload TEXT PRIMARY KEY, user_id INTEGER NOT NULL);
                -- одна строка на оплату: у каждого пароля свой остаток попыток
                CREATE TABLE IF NOT EXISTS payments (
                    charge_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    user_id INTEGER NOT NULL, amount INTEGER NOT NULL,
                    code TEXT NOT NULL UNIQUE, attempts_left INTEGER NOT NULL,
                    activated INTEGER NOT NULL DEFAULT 0,
                    refunded INTEGER NOT NULL DEFAULT 0, paid_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS trials (
                    user_id INTEGER PRIMARY KEY, used INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS grants (
                    user_id INTEGER PRIMARY KEY, granted_at INTEGER NOT NULL);
            """)

    def close(self):
        self.db.close()

    def _value(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        return row[0] if row else None

    def _change(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args).rowcount

    # --- оплата и пароли ----------------------------------------------------
    def create_order(self, user_id):
        payload = "pack:" + secrets.token_urlsafe(16)
        self._change("INSERT INTO orders VALUES (?, ?)", payload, user_id)
        return payload

    def can_pay(self, payload, user_id, currency, amount):
        """Проверка перед списанием звёзд."""
        return (currency == "XTR" and amount == PRICE_STARS
                and self._value("SELECT 1 FROM orders WHERE payload=? AND user_id=?",
                                payload, user_id) is not None
                and self._value("SELECT 1 FROM payments WHERE payload=?", payload) is None)

    def record_payment(self, charge_id, payload, user_id, currency, amount):
        """Выдаёт пароль за оплату. Повтор того же платежа вернёт тот же пароль."""
        if currency != "XTR" or amount != PRICE_STARS:
            raise ValueError(f"неожиданный платёж: {amount} {currency}")
        self._change(
            "INSERT OR IGNORE INTO payments "
            "(charge_id, payload, user_id, amount, code, attempts_left, paid_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            charge_id, payload, user_id, amount, new_code(), PACK_ATTEMPTS, int(time.time()))
        code = self._value("SELECT code FROM payments WHERE charge_id=?", charge_id)
        if code is None:  # крайне редкое совпадение паролей
            raise RuntimeError("не удалось выдать пароль")
        return code

    def defer(self, charge_id, payload, user_id, currency, amount):
        """Откладывает оплату, чтобы записать её позже через record_payment."""
        self.pending[charge_id] = [charge_id, payload, user_id, currency, amount]
        self._save_pending()

    def deferred(self):
        return list(self.pending.values())

    def forget(self, charge_id):
        if self.pending.pop(charge_id, None):
            self._save_pending()

    def _save_pending(self):
        try:
            temp = self.pending_path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.pending), encoding="utf-8")
            temp.replace(self.pending_path)
        except OSError:  # до перезапуска оплата всё равно останется в памяти
            logging.getLogger("quiz").exception("Не удалось сохранить отложенные оплаты")

    def activate(self, user_id, code):
        """Пароль работает только у того, кто его купил."""
        return self._change(
            "UPDATE payments SET activated=1 "
            "WHERE code=? AND user_id=? AND activated=0 AND refunded=0",
            code.upper(), user_id) == 1

    def unused_codes(self, user_id):
        return [r[0] for r in self.db.execute(
            "SELECT code FROM payments WHERE user_id=? AND activated=0 AND refunded=0 "
            "ORDER BY paid_at", (user_id,))]

    # --- попытки ------------------------------------------------------------
    def trial_left(self, user_id):
        used = self._value("SELECT used FROM trials WHERE user_id=?", user_id) or 0
        return max(0, FREE_ATTEMPTS - used)

    def paid_left(self, user_id):
        return self._value(
            "SELECT COALESCE(SUM(attempts_left), 0) FROM payments "
            "WHERE user_id=? AND activated=1 AND refunded=0", user_id)

    def remaining(self, user_id):
        return self.trial_left(user_id) + self.paid_left(user_id)

    def spend(self, user_id):
        """Сначала расходуются бесплатные попытки, потом купленные."""
        if self.trial_left(user_id):
            self._change("INSERT INTO trials VALUES (?, 1) "
                         "ON CONFLICT(user_id) DO UPDATE SET used=used+1", user_id)
            return True
        return self._change(
            "UPDATE payments SET attempts_left=attempts_left-1 WHERE charge_id="
            "(SELECT charge_id FROM payments WHERE user_id=? AND activated=1 "
            "AND refunded=0 AND attempts_left>0 ORDER BY paid_at LIMIT 1)", user_id) == 1

    # --- доступ без оплаты --------------------------------------------------
    def grant(self, user_id):
        return self._change("INSERT OR IGNORE INTO grants VALUES (?, ?)",
                            user_id, int(time.time())) == 1

    def revoke(self, user_id):
        return self._change("DELETE FROM grants WHERE user_id=?", user_id) == 1

    def is_granted(self, user_id):
        return self._value("SELECT 1 FROM grants WHERE user_id=?", user_id) is not None

    def grants(self):
        return [(r[0], r[1]) for r in self.db.execute(
            "SELECT user_id, granted_at FROM grants ORDER BY granted_at")]

    # --- возвраты и сверка --------------------------------------------------
    def payments_of(self, user_id):
        return self.db.execute(
            "SELECT rowid AS id, * FROM payments WHERE user_id=? AND refunded=0 ORDER BY paid_at",
            (user_id,)).fetchall()

    def payment(self, row_id):
        return self.db.execute(
            "SELECT rowid AS id, * FROM payments WHERE rowid=? AND refunded=0", (row_id,)).fetchone()

    def mark_refunded(self, charge_id):
        self._change("UPDATE payments SET refunded=1 WHERE charge_id=?", charge_id)

    def charges(self):
        """charge_id -> возвращён ли."""
        return {r[0]: bool(r[1]) for r in self.db.execute("SELECT charge_id, refunded FROM payments")}

    def stats(self):
        return {
            "sold": self._value("SELECT COUNT(*) FROM payments WHERE refunded=0"),
            "refunded": self._value("SELECT COUNT(*) FROM payments WHERE refunded=1"),
            "stars": self._value("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE refunded=0"),
            "trials": self._value("SELECT COUNT(*) FROM trials"),
            "grants": self._value("SELECT COUNT(*) FROM grants"),
        }
