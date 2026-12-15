"""Ежедневная копия баз в bot/backups/ГГГГ-ММ-ДД. Хранятся последние 14 дней."""
import re
import shutil
import sqlite3
import time
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent.parent
FILES = ["payments.db", "state.db"]  # .env с токеном намеренно не копируется
KEEP = 14


def backup(source=BOT_DIR, target=BOT_DIR / "backups", today=None):
    folder = target / (today or time.strftime("%Y-%m-%d"))
    folder.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in FILES:
        if not (source / name).exists():
            continue
        # SQLite Backup API даёт целый снимок даже при работающем боте
        src, dst = sqlite3.connect(source / name), sqlite3.connect(folder / name)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        copied.append(name)
    days = sorted(d for d in target.iterdir() if d.is_dir() and re.fullmatch(r"\d{4}-\d\d-\d\d", d.name))
    for old in days[:-KEEP]:
        shutil.rmtree(old)
    with open(target / "backup.log", "a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {folder.name}: {', '.join(copied) or 'нечего копировать'}\n")
    return copied


if __name__ == "__main__":
    backup()
