"""Owner screens of the left «Фабрика» menu: role instructions and the executors' tools.

Both read what the factory really uses: roles, floors and pinned models come from the same
tables the director routes by; tool usage is counted from the factory's own events.
"""
from __future__ import annotations

import json
from typing import Any

from .model_selection import FACTORY_ROLES
from . import model_skills

ROLE_TEXT = {
    "architect": "Разбирает задачу, проектирует решение и делит его на шаги для других ролей.",
    "designer": "Делает экраны, макеты и визуальный стиль; планка по рейтингу Design Arena.",
    "developer": "Пишет код по заданию шага и прикладывает доказательства, что он работает.",
    "tester": "Проверяет результат разработчика тестами и сценариями, находит ошибки.",
    "reviewer": "Независимо проверяет план и результат; не может проверять свою же работу.",
    "acceptor": "Принимает итог задачи по поручению владельца: всё ли выполнено.",
    "editor": "Монтирует видео и звук из готовых материалов.",
    "researcher": "Ищет и читает источники, собирает факты со ссылками.",
    "writer": "Пишет тексты: памятки, письма, описания, сценарии.",
    "artist": "Создаёт картинки через модели изображений в пределах лимита на картинку.",
}

TOOL_TEXT = {
    "search": ("Поиск в интернете", "Находит страницы по запросу исполнителя."),
    "read": ("Чтение страницы", "Открывает страницу или документ и берёт текст как источник."),
    "calculate": ("Расчёт", "Считает формулы точно, без «примерно» модели."),
    "image_models": ("Каталог моделей картинок", "Показывает доступные модели изображений и их цены."),
    "generate_image": ("Создание картинки", "Делает изображение выбранной моделью в пределах лимита."),
    "project_files": ("Файлы проекта", "Список файлов подключённого проекта на сервере."),
    "project_read": ("Чтение файла проекта", "Открывает файл проекта на сервере."),
    "project_search": ("Поиск по проекту", "Ищет текст во всех файлах подключённого проекта."),
    "recall": ("Память фабрики", "Достаёт ранее полученный результат шага по ссылке, без повторной оплаты."),
}


def roles(selection: dict[str, Any] | None) -> dict[str, Any]:
    pins = (selection or {}).get("role_models") or {}
    items = []
    for key, title in FACTORY_ROLES.items():
        items.append({
            "role": key, "title": title, "text": ROLE_TEXT.get(key, ""),
            "floor": model_skills.ROLE_FLOORS.get(key, {}),
            "owner_models": list(pins.get(key) or []),
            "choice": "закреплены владельцем" if pins.get(key) else "подбирает директор: планка, затем самый дешёвый",
        })
    return {"roles": items}


def tools(service) -> dict[str, Any]:
    used: dict[str, int] = {}
    failed: dict[str, int] = {}
    last: dict[str, str] = {}
    with service.factory.db.connect() as conn:
        for row in conn.execute("SELECT detail, timestamp FROM events WHERE event_type='director.tool.completed'"):
            try:
                detail = json.loads(row["detail"] or "{}")
            except ValueError:
                continue
            name = detail.get("action")
            if not isinstance(name, str):
                continue
            used[name] = used.get(name, 0) + 1
            if detail.get("ok") is False:
                failed[name] = failed.get(name, 0) + 1
            last[name] = row["timestamp"]
    return {"tools": [{"action": k, "title": t, "text": d, "used": used.get(k, 0),
                       "failed": failed.get(k, 0), "last_used": last.get(k)} for k, (t, d) in TOOL_TEXT.items()]}
