"""Админ-панель: доступ без оплаты, возвраты, сверка платежей, состояние бота."""
import html
import logging
import re
import shutil
import time
from pathlib import Path

from api import ApiError
from ui import button

BOT_DIR = Path(__file__).resolve().parent
BACK = [button("◀ Админ-панель", "ad:menu")]
ASK = {
    "grant": "➕ Кому открыть доступ без оплаты? Пришлите Telegram ID.\nУзнать ID: человек отправляет боту /id.",
    "revoke": "➖ У кого снять выданный доступ? Пришлите Telegram ID.",
    "refund": "↩ Кому вернуть Stars? Пришлите Telegram ID покупателя.",
}
log = logging.getLogger("quiz")


def day(timestamp):
    return time.strftime("%d.%m.%Y", time.localtime(timestamp))


class AdminPanel:
    """Часть QuizBot. Вызывать только после проверки, что пользователь — администратор."""

    def admin_menu(self, user_id):
        self.show(user_id, "<b>👑 Админ-панель</b>", [
            [button("➕ Выдать доступ", "ad:grant"), button("➖ Снять доступ", "ad:revoke")],
            [button("📋 Выданные доступы", "ad:list")],
            [button("↩ Вернуть Stars", "ad:refund"), button("🧾 Сверка платежей", "ad:reconcile")],
            [button("🩺 Состояние бота", "ad:health")],
            [button("◀ В меню", "home")]])

    def admin_command(self, user_id, command, argument):
        """True, если это админ-команда."""
        actions = {"/grant": "grant", "/revoke": "revoke", "/refund": "refund"}
        views = {"/admin": self.admin_menu, "/grants": self.admin_grants,
                 "/health": self.admin_health, "/reconcile": self.admin_reconcile}
        if command in views:
            views[command](user_id)
        elif command in actions:
            if argument:
                self.admin_id_entered(user_id, actions[command], argument)
            else:
                self.admin_ask(user_id, actions[command])
        else:
            return False
        return True

    def admin_button(self, user_id, args):
        what = args[0]
        if what in ASK:
            self.admin_ask(user_id, what)
        elif what == "menu":
            self.admin_menu(user_id)
        elif what == "list":
            self.admin_grants(user_id)
        elif what == "health":
            self.admin_health(user_id)
        elif what == "reconcile":
            self.admin_reconcile(user_id)
        elif what == "revokeok":
            self.admin_revoke(user_id, int(args[1]))
        elif what in ("pay", "payok"):
            payment = self.billing.payment(int(args[1]))
            if not payment:
                return "Платёж не найден или уже возвращён"
            if what == "payok":
                self.admin_refund(user_id, payment)
            else:
                self.show(user_id, f"⚠ Вернуть {payment['amount']} ⭐ пользователю "
                          f"<code>{payment['user_id']}</code>?\nОплата от {day(payment['paid_at'])}. "
                          "Пароль и остаток попыток по ней отключатся. Действие необратимо.",
                          [[button("⚠ Подтвердить возврат", f"ad:payok:{payment['id']}")], BACK])

    def admin_ask(self, user_id, action):
        self.state(user_id).ask = action
        self.show(user_id, ASK[action], [BACK])

    def admin_id_entered(self, user_id, action, text):
        if not re.fullmatch(r"[0-9]{1,16}", text):  # ID в Telegram не длиннее 52 бит
            self.state(user_id).ask = action
            return self.show(user_id, "Нужен числовой ID (только цифры). Пришлите ещё раз.", [BACK])
        target = int(text)
        if action == "grant":
            self.admin_grant(user_id, target)
        elif action == "revoke":
            if not self.billing.is_granted(target):
                return self.show(user_id, f"У <code>{target}</code> нет выданного доступа.", [BACK])
            self.show(user_id, f"⚠ Снять выданный доступ у <code>{target}</code>?\n"
                      "Купленные попытки это не затронет.",
                      [[button("⚠ Снять доступ", f"ad:revokeok:{target}")], BACK])
        else:
            self.admin_payments(user_id, target)

    def notify(self, target, text):
        try:
            self.api.call("sendMessage", chat_id=target, text=text)
            if target in self.users:
                self.users[target].stale = True
                self.store.save(target, self.users[target])
            return True
        except (ApiError, OSError):
            return False

    def admin_grant(self, user_id, target):
        if not self.billing.grant(target):
            return self.show(user_id, f"У <code>{target}</code> доступ уже выдан.", [BACK])
        log.info("Доступ выдан: user=%s админом %s", target, user_id)
        told = self.notify(target, "✅ Администратор открыл вам доступ. Нажмите /start.")
        tail = "" if told else "\nСообщить не удалось: человек ещё не писал боту, но доступ действует."
        self.show(user_id, f"✅ Доступ выдан <code>{target}</code>.{tail}", [BACK])

    def admin_revoke(self, user_id, target):
        removed = self.billing.revoke(target)
        if removed:
            log.info("Доступ снят: user=%s админом %s", target, user_id)
            self.notify(target, "Выданный вам администратором доступ закрыт.")
        self.show(user_id, "Доступ снят." if removed else "Доступ уже был снят.", [BACK])

    def admin_grants(self, user_id):
        grants = self.billing.grants()
        text = "\n".join(f"<code>{uid}</code> — с {day(when)}" for uid, when in grants[-100:])
        self.show(user_id, f"Выданные доступы ({len(grants)}):\n{text}" if grants
                  else "Выданных доступов нет.", [BACK])

    def admin_payments(self, user_id, target):
        payments = self.billing.payments_of(target)
        if not payments:
            return self.show(user_id, f"У <code>{target}</code> нет платежей для возврата.", [BACK])
        keyboard = [[button(
            f"{day(p['paid_at'])} · {p['amount']} ⭐ · осталось {p['attempts_left']}"
            + ("" if p["activated"] else " · не активирован"), f"ad:pay:{p['id']}")]
            for p in payments[-20:]]
        self.show(user_id, f"Платежи <code>{target}</code>. Какой вернуть?", keyboard + [BACK])

    def admin_refund(self, user_id, payment):
        charge, buyer = payment["charge_id"], payment["user_id"]
        log.info("ВОЗВРАТ запрошен: user=%s charge=%s админом %s", buyer, charge, user_id)
        try:
            self.api.call("refundStarPayment", user_id=buyer, telegram_payment_charge_id=charge)
        except ApiError as e:
            if "ALREADY_REFUNDED" not in str(e):
                return self.show(user_id, f"Telegram не выполнил возврат: {html.escape(str(e))}", [BACK])
        except OSError:
            return self.show(user_id, "⚠ Нет ответа от Telegram: неизвестно, прошёл ли возврат. "
                             "Проверьте «Сверку платежей» или повторите — дважды Telegram не вернёт.",
                             [[button("🔁 Повторить", f"ad:payok:{payment['id']}")], BACK])
        self.billing.mark_refunded(charge)
        log.info("ВОЗВРАТ выполнен: user=%s charge=%s", buyer, charge)
        self.notify(buyer, "Ваш платёж возвращён, пароль по нему отключён. Вопросы: /paysupport")
        self.show(user_id, "✅ Звёзды возвращены.", [BACK])

    def star_transactions(self):
        offset = 0
        while True:
            page = self.api.call("getStarTransactions", offset=offset, limit=100)["transactions"]
            yield from page
            if len(page) < 100:
                return
            offset += len(page)

    def admin_reconcile(self, user_id):
        """Только чтение: сравнивает базу с историей Stars в Telegram."""
        incoming, refunded = {}, set()
        try:
            for item in self.star_transactions():
                if (item.get("source") or {}).get("type") == "user":
                    incoming[item["id"]] = item["source"]["user"]["id"]
                elif (item.get("receiver") or {}).get("type") == "user":
                    refunded.add(item["id"])
        except (ApiError, OSError) as e:
            return self.show(user_id, f"Не удалось получить историю: {html.escape(str(e))}", [BACK])
        known = self.billing.charges()
        problems = []
        for charge, buyer in incoming.items():
            if charge not in known and charge not in refunded:
                problems.append(f"Оплата есть в Telegram, но не в базе: user <code>{buyer}</code>, "
                                f"<code>{html.escape(charge)}</code>")
        for charge, done in known.items():
            if charge in refunded and not done:
                problems.append(f"Возвращено вне бота, а доступ открыт: <code>{html.escape(charge)}</code>")
            elif charge not in incoming:
                problems.append(f"Есть в базе, но не в Telegram: <code>{html.escape(charge)}</code>")
        head = f"🧾 Платежей в Telegram: {len(incoming)}, в базе: {len(known)}."
        body = "\n".join(problems[:15]) if problems else "Расхождений нет."
        self.show(user_id, f"{head}\n\n{body}", [BACK])

    def admin_health(self, user_id):
        def size(name):
            path = BOT_DIR / name
            return f"{path.stat().st_size // 1024} КБ" if path.exists() else "нет"

        up = int(self.clock() - self.started)
        stats = self.billing.stats()
        running = [s.session for s in self.users.values() if s.session]
        free = shutil.disk_usage(BOT_DIR).free // 2**30
        self.show(user_id, "\n".join([
            "<b>🩺 Состояние бота</b>",
            f"Работает: {up // 86400} д {up % 86400 // 3600} ч {up % 3600 // 60} мин",
            f"Пользователей: {len(self.users)}",
            f"Идут экзамены: {len(running)}",
            f"Оплат: {stats['sold']} ({stats['stars']} ⭐), возвратов: {stats['refunded']}",
            f"Тратили бесплатные попытки: {stats['trials']}, выданных доступов: {stats['grants']}",
            f"payments.db: {size('payments.db')}, state.db: {size('state.db')}, лог: {size('bot.log')}",
            f"Свободно на диске: {free} ГБ",
        ]), [BACK])
