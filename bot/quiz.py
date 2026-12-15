"""Логика экзамена (без Telegram)."""
import random
import secrets
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Question:
    text: str
    options: tuple
    correct: int


def _reorder(q, order):
    return Question(q.text, tuple(q.options[i] for i in order), order.index(q.correct))


@dataclass(frozen=True)
class Exam:
    title: str
    minutes: int
    pass_percent: int
    groups: list  # (сколько взять, id вопросов группы) в порядке показа
    questions: dict
    note: str = ""

    @property
    def size(self):
        return sum(take for take, _ in self.groups)

    def draw(self, rng=random):
        """Выбор вопросов как в плеере Storyline."""
        used, picked = set(), []
        for take, ids in self.groups:
            pool = [i for i in ids if i not in used]
            if len(pool) < take:  # свежих не хватает — добираем из уже взятых
                pool += rng.sample([i for i in ids if i in used], take - len(pool))
            batch = rng.sample(pool, take)
            used.update(batch)
            picked += batch
        # Перемешиваются все варианты, включая «всё перечисленное»
        result = []
        for i in picked:
            q = self.questions[i]
            result.append(_reorder(q, rng.sample(range(len(q.options)), len(q.options))))
        return result


@dataclass
class Session:
    label: str
    questions: list
    deadline: float
    rules: Exam
    person: list
    pos: int = 0
    right: int = 0
    mistakes: list = field(default_factory=list)  # (Question, выбранный вариант)
    sid: str = field(default_factory=lambda: secrets.token_hex(3))

    @classmethod
    def start(cls, label, rules, person, now):
        return cls(label, rules.draw(), now + rules.minutes * 60, rules, person)

    @property
    def done(self):
        return self.pos >= len(self.questions)

    @property
    def current(self):
        return self.questions[self.pos]

    def answer(self, choice):
        q = self.current
        ok = choice == q.correct
        if ok:
            self.right += 1
        else:
            self.mistakes.append((q, choice))
        self.pos += 1
        return ok
