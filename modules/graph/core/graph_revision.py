# -*- coding: utf-8 -*-
"""graph_revision.py — ревизия графа `graph_validated`: одно правило на сервер и клиент.

Ревизия — целое число в самом графе (`graph["graph_revision"]`): клиент
получает её тем же скачиванием, что и граф, и возвращает серверу заголовком
`If-Match`. Поднимает её только одна точка записи — `app/services/graph_store`
(сервер); здесь лишь чтение, общее для обеих сторон (без Qt и без FastAPI).
Файл без поля — ревизия 0 (записан до появления точки).
"""
from __future__ import annotations

REVISION_KEY = "graph_revision"

#: Ревизия СТРУКТУРЫ графа (всё, кроме текстового слоя): номер последней
#: записи графа целиком (`write_graph`). Слияние OCR и `binding/apply` правят
#: только текстовый слой и её не поднимают. Графовая вкладка, которая текст не
#: правит («Контуры», простой редактор), сверяется с ней, а текстовый слой
#: сервер берёт с диска (проверка починки 07.12: иначе слияние OCR под
#: открытой вкладкой «Контуры» навсегда запирало сохранение контуров 409-м).
STRUCT_REVISION_KEY = "graph_struct_revision"

#: Текстовый слой графа: его пишут вкладка «Привязка подписей», «Ручная
#: правка», слияние OCR и `binding/apply`.
TEXT_LAYER_KEYS = ("text_blocks", "bindings", "text_binding")


def revision_of(graph) -> int:
    if not isinstance(graph, dict):
        return 0
    try:
        return int(graph.get(REVISION_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def struct_revision_of(graph) -> int:
    """Ревизия структуры; у графа без поля — его ревизия (записан целиком)."""
    if not isinstance(graph, dict):
        return 0
    try:
        value = graph.get(STRUCT_REVISION_KEY)
        return int(value) if value is not None else revision_of(graph)
    except (TypeError, ValueError):
        return revision_of(graph)
