"""Состояние пользователей (экран, идущий тест, анкета). Переживает перезапуск."""
import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field

from quiz import Question, Session

KEEP_SECONDS = 7 * 24 * 3600


@dataclass
class UserState:
    session: Session = None
    form: dict = None      # анкета перед экзаменом
    result: dict = None    # итог последнего экзамена и страницы разбора
    screen: int = 0        # id сообщения с текущим экраном
    protected: bool = False  # экран отправлен с запретом пересылки и копирования
    view: str = ""         # "result" — на экране итог или разбор, их надо очистить по времени
    stale: bool = False    # под экраном появились сообщения — следующий прислать заново
    panel: int = 0         # id сообщения с постоянными кнопками
    panel_kind: str = ""
    ask: str = ""          # админ: ждём Telegram ID для этого действия
    fails: int = 0         # неверные пароли подряд
    locked_until: float = 0
    receipts: list = field(default_factory=list)  # id чеков об оплате: «Очистка» их не трогает


def _dump_question(q):
    return [q.text, list(q.options), q.correct]


def _load_question(data):
    return Question(data[0], tuple(data[1]), data[2])


def _dump_session(s):
    return {"label": s.label, "pos": s.pos, "right": s.right, "sid": s.sid,
            "deadline": s.deadline, "person": s.person,
            "questions": [_dump_question(q) for q in s.questions],
            "mistakes": [[_dump_question(q), choice] for q, choice in s.mistakes]}


def _load_session(data, exams):
    if not data.get("exam", True):  # тренировка из прежней версии — режима больше нет
        return None
    return Session(
        label=data["label"], pos=data["pos"], right=data["right"],
        sid=data["sid"], deadline=data["deadline"], person=data["person"],
        questions=[_load_question(q) for q in data["questions"]],
        mistakes=[(_load_question(q), choice) for q, choice in data["mistakes"]],
        rules=exams[data["label"]])


class Store:
    def __init__(self, path, exams):
        self.exams = exams
        self.db = sqlite3.connect(str(path), timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS users "
                            "(user_id INTEGER PRIMARY KEY, data TEXT NOT NULL, updated INTEGER NOT NULL)")

    def close(self):
        self.db.close()

    def save(self, user_id, state):
        data = asdict(UserState(**{**state.__dict__, "session": None}))
        if state.session:
            data["session"] = _dump_session(state.session)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO users VALUES (?, ?, ?)",
                            (user_id, json.dumps(data, ensure_ascii=False), int(time.time())))

    def load_all(self):
        users = {}
        for user_id, raw, updated in self.db.execute("SELECT user_id, data, updated FROM users"):
            data = json.loads(raw)
            if time.time() - updated > KEEP_SECONDS:  # старое не восстанавливаем
                data.update(session=None, form=None, result=None, ask="")
            session = data.get("session")
            if session:
                try:
                    data["session"] = _load_session(session, self.exams)
                except KeyError:  # раздел переименовали или убрали
                    data["session"] = None
            users[user_id] = UserState(**data)
        return users
