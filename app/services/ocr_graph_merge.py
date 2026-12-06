"""
Слияние результата OCR в общий граф-JSON.

Чистая схема: текст-блоки живут в графе (`graph["text_blocks"]`), привязки —
в `graph["bindings"]`. Сырой `ocr_result.json` остаётся как есть (вывод OCR),
а этот модуль переносит его блоки в граф в точке схождения параллельных веток
(конец OCR-таска и/или создание graph_validated — «кто закончил последним»).

Привязка v3 (п. 23 плана работ, Ф1-Д.2): id блока — место на листе + номер
прогона OCR, повторный прогон сопоставляет блоки по месту и НЕ сдвигает
привязки оператора (`modules/graph/core/text_binding.py`). Идемпотентно:
тот же результат OCR второй раз не вливается (отпечаток в заголовке листа).
Лист старого формата (позиционные `block_N`) с текстом:
  * без нового прогона (`new_run=False` — страховка «Проверки схемы») —
    не трогается, как и раньше;
  * с новым прогоном и без правок оператора — переводится в v3;
  * с новым прогоном и правками оператора — НЕ сливается (запрет повторного
    OCR, сервер отказывает уже на `POST /ocr/start`; здесь — страховка).
"""

import json
import os
import logging
from pathlib import Path
from typing import Union

from modules.graph.core import text_binding

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


def ocr_target_blocks(ocr_result: dict) -> list[dict]:
    """Бинд-блоки ocr_result: только target (как в «бусине»); secondary —
    прочие подписи, в общий слой привязки не берём."""
    out: list[dict] = []
    for b in (ocr_result.get("target") or []):
        bbox = b.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        out.append({
            "bbox": [float(v) for v in bbox],
            "text": b.get("text", "") or "",
            "confidence": float(b.get("confidence", 0) or 0),
            "source": b.get("source") or b.get("class") or "target",
        })
    return out


def ocr_blocks_to_text_blocks(ocr_result: dict, run: int = 1) -> list[dict]:
    """Блоки ocr_result -> text_blocks графа с устойчивыми id прогона `run`."""
    graph: dict = {"text_blocks": []}
    if run > 1:
        graph[text_binding.HEADER_KEY] = {
            "version": text_binding.FORMAT_VERSION, "ocr_run": run - 1}
    text_binding.merge_run(graph, ocr_target_blocks(ocr_result))
    return graph["text_blocks"]


def merge_ocr_result_into_graph(
    graph_path: PathLike,
    ocr_result_path: PathLike,
    force: bool = False,
    new_run: bool = False,
    prior_ocr: dict | None = None,
    tab_saved: bool = False,
    accept_differs: bool = False,
) -> int:
    """Слить блоки из ocr_result.json в graph["text_blocks"].

    Возвращает число блоков нового прогона (0 — нечего сливать или пропуск).
    `new_run=True` — зовёт конец OCR-таска: результат свежий, и лист старого
    формата без правок оператора законно переводится в v3. `force` — то же
    для старого листа без нового прогона (ручные инструменты).
    `prior_ocr` — прежний сырой ocr_result (из него собран старый лист),
    `tab_saved` — вкладка привязки лист сохраняла: по ним видны правки
    старого листа без привязок (`text_binding.legacy_rerun_blocked`).
    `accept_differs` — оператор подтвердил замену текста свежим OCR
    (`POST /ocr/start?force=true`, ревью Fable R2-1).
    """
    graph_path = Path(graph_path)
    ocr_result_path = Path(ocr_result_path)
    if not graph_path.exists() or not ocr_result_path.exists():
        return 0

    try:
        with open(graph_path, encoding="utf-8") as f:
            graph = json.load(f)
    except Exception as exc:  # noqa: BLE001
        logger.warning("merge_ocr: не удалось прочитать граф %s: %s", graph_path, exc)
        return 0

    fmt = text_binding.format_of(graph)
    if fmt == "legacy" and not (new_run or force):
        return 0  # старый лист без нового прогона — как и раньше, не трогаем

    try:
        with open(ocr_result_path, encoding="utf-8") as f:
            ocr = json.load(f)
    except Exception as exc:  # noqa: BLE001
        logger.warning("merge_ocr: не удалось прочитать OCR %s: %s", ocr_result_path, exc)
        return 0

    src_blocks = ocr_target_blocks(ocr)
    if (fmt == "v3" and not force and text_binding.header(graph).get("ocr_sha")
            == text_binding.ocr_fingerprint(src_blocks)):
        return 0  # этот результат OCR уже влит — номер прогона не тратим

    try:
        raw_prior = (ocr_target_blocks(prior_ocr)
                     if isinstance(prior_ocr, dict) else None)
        stats = text_binding.merge_run(graph, src_blocks,
                                       raw_blocks=raw_prior,
                                       tab_saved=tab_saved,
                                       accept_differs=accept_differs)
    except text_binding.LegacyRerunBlocked as exc:
        # Сюда доходит только мимо гейта `POST /ocr/start` (прямой вызов
        # задачи, гонка). Граф не трогаем: правки оператора дороже свежего
        # текста; сырой ocr_result на диске остаётся.
        logger.warning("merge_ocr: %s — граф %s не изменён (%s)",
                       "повторный OCR на листе старого формата", graph_path, exc)
        return 0

    # ⛔ Через временный файл: `open(path, "w")` УСЕКАЕТ граф в нулевой размер
    # ещё до того, как в него что-то ляжет, и падение посреди `json.dump`
    # (диск кончился, воркер убит по таймауту) оставляет оператора без графа
    # вовсе. `Path.replace` == `os.replace`: атомарен на POSIX, перезаписывает
    # на Windows (блок 5; тот же класс, что `/ocr/binding/apply`).
    # ⚠ Суффикс PID — по тому же правилу, что у двух соседних писателей:
    # общий черновик переносит гонку на шаг раньше (`acks_late`,
    # `worker_concurrency=2`).
    tmp_path = graph_path.with_suffix(f".merge.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(graph, f, ensure_ascii=False, indent=2)
        tmp_path.replace(graph_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("merge_ocr: не удалось записать граф %s: %s", graph_path, exc)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return 0

    logger.info("merge_ocr: прогон %s в %s: %s", stats.get("run"),
                graph_path.name, stats)
    return len(src_blocks)
