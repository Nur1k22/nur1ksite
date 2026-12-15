"""Читает экзамены из экспортов Articulate Storyline (папка Tests/)."""
import html
import json
import re
from pathlib import Path

from quiz import Exam, Question

# Название раздела бота -> папка оригинального теста
FOLDERS = {
    "БПИГК": "БПиГК",
    "Инструкторы: обучение": "Тест для кандидатов в инструкторы по обучению",
    "Инструкторы: открытие": "Тест для кандидатов в инструкторы подготовки и открытия",
    "DLIM": "DLIM тестирование",
    "Тестирование LT": "Тестирование LT",
}


def _load(path):
    """Файл вида window.globalProvideData('data', '<json в строке JS>')."""
    source = path.read_text(encoding="utf-8-sig")
    start = source.index(",", source.index("globalProvideData(")) + 1
    body = source[start:source.rindex(")")].strip()[1:-1]
    return json.loads(re.sub(r"\\(['\\])", r"\1", body))


def _walk(node):
    if isinstance(node, dict):
        yield node
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _walk(child)


def _clean(text):
    return " ".join(html.unescape(text).split())


def _question(slide):
    interaction = slide["interactions"][0]
    ids = [c["id"].removeprefix("choice_") for c in interaction["choices"]]
    right = [a["id"] for a in interaction["answers"] if a.get("status") == "correct"]
    if len(right) != 1 or right[0] not in ids:
        raise ValueError(f"не один правильный ответ: {interaction['lmstext'][:60]}")
    options = tuple(_clean(c["lmstext"]) for c in interaction["choices"])
    return Question(_clean(interaction["lmstext"]), options, ids.index(right[0]))


def _result_note(base, data):
    """Текст с экрана результата: что сделать после теста."""
    for scene in data["scenes"]:
        for slide in scene["slides"]:
            if "html5url" not in slide:
                continue
            for node in _walk(_load(base / slide["html5url"])):
                text = node.get("altText")
                if isinstance(text, str):
                    text = _clean(re.sub(r"<[^>]+>", " ", text))
                    if text.startswith("Сделайте"):
                        return text
    return ""


def load_exam(base):
    base = Path(base)
    data = _load(base / "html5" / "data" / "js" / "data.js")
    quiz = data["quizzes"][0]
    draws = {n["id"]: n for n in _walk(data["scenes"]) if n.get("kind") == "slidedraw"}
    groups = []
    for ref in quiz["sliderefs"]:
        draw = draws[ref["id"].split(".")[-1]]
        refs = draw["sliderefs"]
        # Закреплённые и связанные вопросы бот не умеет — лучше упасть, чем выбрать иначе
        if not draw["shuffle"] or any(r["shuffleinclude"] or r["linknext"] or r["linkprev"] for r in refs):
            raise ValueError(f"{base.name}: неподдерживаемые настройки группы вопросов")
        groups.append((draw["shufflecount"], tuple(r["id"].split(".")[-1] for r in refs)))
    return Exam(
        title=_clean(quiz["lmstext"]),
        minutes=data["timers"][0]["duration"] // 60000,
        pass_percent=quiz["passPercent"],
        groups=groups,
        questions={s["id"]: _question(s) for s in data["slideBank"]["slides"]},
        note=_result_note(base, data),
    )


def load_exams(tests_dir):
    return {label: load_exam(Path(tests_dir) / folder) for label, folder in FOLDERS.items()}
