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


def revision_of(graph) -> int:
    if not isinstance(graph, dict):
        return 0
    try:
        return int(graph.get(REVISION_KEY) or 0)
    except (TypeError, ValueError):
        return 0
