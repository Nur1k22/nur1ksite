"""Один чистый экран в чате и постоянные кнопки под полем ввода."""
from api import ApiError

KB_START = "🏠 Старт"
KB_TESTS = "📝 Тесты"
KB_ACCESS = "💳 Доступ"
KB_CLEAR = "🧹 Очистка"
KB_CANCEL = "✖ Отмена"
KB_ADMIN = "👑 Админ"
# текст кнопки -> одноимённая команда
KEYS = {KB_START: "/start", KB_TESTS: "/tests", KB_ACCESS: "/access",
        KB_CLEAR: "/clear", KB_CANCEL: "/cancel", KB_ADMIN: "/admin"}
PANEL_TEXT = "⌨ Кнопки — внизу экрана."
SWEEP_WINDOW = 300  # сколько сообщений назад стирает «Очистка»


def button(text, data):
    return {"text": text, "callback_data": data}


def panel_markup(kind):
    if kind == "basic":
        rows = [[KB_START, KB_ACCESS]]
    else:
        rows = [[KB_START, KB_TESTS], [KB_ACCESS, KB_CLEAR], [KB_CANCEL]]
        if kind == "admin":
            rows[-1].append(KB_ADMIN)
    return {"keyboard": [[{"text": t} for t in row] for row in rows],
            "resize_keyboard": True, "is_persistent": True}


class Screen:
    def __init__(self, api):
        self.api = api

    def delete(self, chat_id, message_id):
        try:
            self.api.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except ApiError:
            pass  # уже удалено или старше 48 часов

    def panel(self, state, chat_id, kind):
        """Ставит нужные постоянные кнопки. True — если пришлось отправить новое сообщение."""
        if state.panel and state.panel_kind == kind:
            return False
        old = state.panel
        sent = self.api.call("sendMessage", chat_id=chat_id, text=PANEL_TEXT,
                             reply_markup=panel_markup(kind))
        state.panel, state.panel_kind = sent["message_id"], kind
        if old:
            self.delete(chat_id, old)
        return True

    def show(self, state, chat_id, text, keyboard=None, fresh=False, protect=False, copyable=False):
        """Редактирует текущий экран; fresh — присылает новым сообщением (с уведомлением).

        protect — запретить пересылку и копирование, copyable — с экрана нужно копировать.
        Защита задаётся только при отправке и переживает редактирование, поэтому при её
        смене нужно новое сообщение.
        """
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "reply_markup": {"inline_keyboard": keyboard or []}}
        switch = (protect and not state.protected) or (copyable and state.protected)
        if state.screen and not fresh and not switch:
            try:
                self.api.call("editMessageText", message_id=state.screen, **params)
                return
            except ApiError as e:
                if "not modified" in str(e):
                    return
        old = state.screen
        state.screen = self.api.call("sendMessage", protect_content=protect, **params)["message_id"]
        state.protected = protect
        if old:
            self.delete(chat_id, old)

    def sweep(self, state, chat_id, top):
        """Стирает последние сообщения чата, включая прошлые запуски бота. Чеки остаются."""
        ids = [i for i in range(max(1, top - SWEEP_WINDOW), top + 1) if i not in state.receipts]
        for start in range(0, len(ids), 100):
            try:
                self.api.call("deleteMessages", chat_id=chat_id, message_ids=ids[start:start + 100])
            except ApiError:
                pass
        state.screen = state.panel = 0
