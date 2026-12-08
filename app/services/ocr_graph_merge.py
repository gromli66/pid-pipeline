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
import logging
from pathlib import Path
from typing import Union

from app.core.errors import OcrGraphMergeError, OcrRerunBlockedError
from app.services import graph_store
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

    Отказы — исключениями, не нулём (п. 23): граф не читается/не пишется —
    `OcrGraphMergeError`; повторный прогон на старом листе с правками —
    `OcrRerunBlockedError`; замок не взят — `GraphLockTimeout`.
    """
    graph_path = Path(graph_path)
    ocr_result_path = Path(ocr_result_path)
    if not graph_path.exists() or not ocr_result_path.exists():
        return 0

    try:
        with open(ocr_result_path, encoding="utf-8") as f:
            ocr = json.load(f)
    except (OSError, ValueError) as exc:
        logger.warning("merge_ocr: не удалось прочитать OCR %s: %s", ocr_result_path, exc)
        return 0
    src_blocks = ocr_target_blocks(ocr)
    raw_prior = (ocr_target_blocks(prior_ocr)
                 if isinstance(prior_ocr, dict) else None)
    stats: dict = {}

    def _mutate(graph: dict) -> bool:
        fmt = text_binding.format_of(graph)
        if fmt == "legacy" and not (new_run or force):
            return False  # старый лист без нового прогона — как и раньше, не трогаем
        if (fmt == "v3" and not force and text_binding.header(graph).get("ocr_sha")
                == text_binding.ocr_fingerprint(src_blocks)):
            return False  # этот результат OCR уже влит — номер прогона не тратим
        try:
            stats.update(text_binding.merge_run(
                graph, src_blocks, raw_blocks=raw_prior, tab_saved=tab_saved,
                accept_differs=accept_differs))
        except text_binding.LegacyRerunBlocked as exc:
            # Сюда доходит только мимо гейта `POST /ocr/start` (прямой вызов
            # задачи, гонка). Граф не трогаем: правки оператора дороже свежего
            # текста. Но и «готово» не объявляем (п. 23): стадия OCR падает
            # с причиной, которую оператор прочтёт в «Этапах».
            logger.error("merge_ocr: повторный OCR на листе старого формата "
                         "с правками оператора — граф %s не изменён (%s)",
                         graph_path, exc)
            raise OcrRerunBlockedError(
                "Повторное распознавание не влито в граф: на листе старого "
                "формата есть правки оператора, новый прогон сдвинул бы "
                f"привязки ({exc}). Граф не изменён.", stage="ocr") from exc
        return True

    # ⛔ Запись — ТОЛЬКО через одну точку `graph_store` (ревизия + замок,
    # починка ревью п. 23): чтение, слияние и запись идут под одним файловым
    # замком, а ревизия растёт — вкладка, открытая до этого прогона,
    # получит 409 вместо того, чтобы молча затереть его своим сохранением.
    # Атомарность (черновик + `os.replace`) — там же.
    # ⚠ `GraphLockTimeout` наружу: это честный отказ этапа (решение №8),
    # а не «слили 0 блоков». Битый/незаписываемый граф — тоже (п. 23):
    # прежний `return 0` был неотличим от «сливать нечего», этап зеленел
    # без текста в графе.
    try:
        rev = graph_store.update_graph(graph_path, _mutate)
    except (OSError, ValueError) as exc:
        logger.error("merge_ocr: граф %s не прочитан/не записан: %s",
                     graph_path, exc, exc_info=True)
        raise OcrGraphMergeError(
            f"Текст не влит в граф: граф {graph_path.name} не прочитан или не "
            f"записан ({exc}). Граф на диске не изменён.",
            stage="ocr", cause=exc) from exc
    if rev is None:
        return 0

    logger.info("merge_ocr: прогон %s в %s (ревизия %s): %s", stats.get("run"),
                graph_path.name, rev, stats)
    return len(src_blocks)
