"""Поколение листа (В4 16.10, п. 25 плана работ; колонка `diagrams.generation`, миграция 0014).

Откат бегущие задачи не останавливает: задача, запущенная до отката, дописывает
статус и строки уже ПОСЛЕ него («поздняя запись»). Поэтому у листа есть номер
поколения: каждое событие, обесценивающее бегущие задачи (откат, переоткрытие
CVAT, сохранение рамки; поворот — когда появится, п. 37), увеличивает номер, а
задача, начавшая работу при другом номере, свои записи не коммитит — сторож
`worker/utils/generation_guard.py`.

Номер увеличивается в ТОЙ ЖЕ транзакции, что и сам откат: либо оба видны, либо
ни одного.
"""

from typing import Optional

#: Имя заголовка Celery, которым задача несёт номер поколения (повторы и
#: следующие этапы цепочки наследуют его от породившей задачи).
GENERATION_HEADER = "pid_generation"


def next_generation(current: Optional[int]) -> int:
    """Следующий номер: NULL (лист ни разу не откатывали) → 1."""
    return (current or 0) + 1


def bump_generation(diagram) -> int:
    """Увеличить поколение листа в текущей транзакции; коммит — за вызывающим."""
    diagram.generation = next_generation(diagram.generation)
    return diagram.generation


def generation_header(diagram_uid, generation: Optional[int]) -> dict:
    """Заголовок для `send_task(..., headers=...)`: номер, при котором задачу поставили."""
    return {GENERATION_HEADER: {"uid": str(diagram_uid), "gen": generation}}
