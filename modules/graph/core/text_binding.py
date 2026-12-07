# -*- coding: utf-8 -*-
"""text_binding.py — привязка подписей v3: устойчивые id текстовых блоков.

Зачем (п. 23 плана работ, Ф1-Д.2). До v3 id блока был ПОЗИЦИОННЫМ: `block_N`
— номер блока в выдаче OCR (`app/services/ocr_graph_merge.py`), а вкладка
«Привязка подписей» при каждом сохранении перенумеровывала блоки заново.
Повторный прогон OCR отдаёт блоки в другом порядке, и привязка оператора
`{block_id: "block_7", node_id: ...}` молча начинала указывать на ЧУЖУЮ
подпись. Ошибку не видно ни в логе, ни на экране — KKS просто уезжает.

Что в v3:

* **id = место на листе + номер прогона OCR.** `r{run}_{x1}_{y1}_{x2}_{y2}`,
  рамка округлена до пикселя. Блок получает id ОДИН раз — в прогоне, где его
  впервые увидели, — и больше его не меняет: следующий прогон сопоставляет
  свои блоки со старыми ПО МЕСТУ (перекрытие рамок), а не по порядку. Место
  берётся из самого id, а не из текущего `bbox`: привязка двигает рамку к
  цели, и по `bbox` привязанный блок уже не нашёлся бы.
  Две рамки, совпавшие после округления, различаются суффиксом `_2`, `_3`;
  суффиксы раздаются по содержимому, а не по порядку выдачи OCR.
* **Ручные блоки** (нарисованные оператором): `m_{x1}_{y1}_{x2}_{y2}` — OCR о
  них ничего не знает и повторный прогон их не трогает.
* **У привязки есть `origin`: `auto | operator`.** Повторный прогон снимает
  только авто-привязки удалённых блоков; привязку оператора не трогает никто,
  кроме оператора.
* **Удалённые блоки помечаются, а не выбрасываются**: `merged_into = -1`
  (давнее соглашение редактора привязки — его фильтруют ВСЕ читатели) плюс
  `deleted = {"by": "ocr"|"operator", "run": N}`. Надгробие нужно для
  повторного прогона: блок, удалённый оператором, при следующем OCR снова
  найдётся на том же месте и без надгробия воскрес бы дублем.
* **Заголовок формата** — `graph["text_binding"] = {"version": 3,
  "ocr_run": N, "ocr_sha": ...}`. Файл без заголовка, но с блоками — старый
  (позиционные id). Он читается как есть, id в нём не переписываются: место
  блока по старому id не восстановить, поэтому повторный OCR на таком листе
  с правками оператора ЗАПРЕЩЁН (`legacy_rerun_blocked`) — и на сервере, и
  кнопкой клиента.

Модуль без Qt и без numpy: его импортируют и сервер (слияние OCR), и клиент
(обе «двери» записи привязки — вкладка привязки и OCR-слой ручной правки).
Две реализации одного правила разъехались бы — ровно это и было с `block_N`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

logger = logging.getLogger(__name__)

FORMAT_VERSION = 3
HEADER_KEY = "text_binding"

ORIGIN_AUTO = "auto"
ORIGIN_OPERATOR = "operator"
ORIGINS = (ORIGIN_AUTO, ORIGIN_OPERATOR)

# Метка блока, текст или рамку которого правил оператор (обе двери: вкладка
# привязки и OCR-слой). Повторный прогон такой блок не перезаписывает и не
# хоронит — как привязанный оператором (ревью Fable R2-2).
EDITED_KEY = "edited"

DELETED_BY_OCR = "ocr"
DELETED_BY_OPERATOR = "operator"

# Что повторный прогон оставил оператору на проверку (`header.attention`).
ATTN_NOT_CONFIRMED = "not_confirmed"
ATTN_ABSORBED = "absorbed"      # блок подтверждён, но внутри прочитано ещё

# Доля площади нового блока, лежащая внутри блока оператора, при которой
# новый блок считается КУСКОМ его подписи (прогон разрезал «10LAB20 AA101»
# на два) и в лист не добавляется — иначе поверх подписи оператора легли бы
# дубли.
ABSORB_COVER = 0.7

# Порог сопоставления блоков двух прогонов по перекрытию рамок. Подпись
# высотой 12 px при сдвиге на 3 px сохраняет IoU ~0.6; соседние подписи
# одной строки не перекрываются вовсе.
MATCH_IOU = 0.5

_OCR_ID_RE = re.compile(r"^r(\d+)_(-?\d+)_(-?\d+)_(-?\d+)_(-?\d+)(?:_(\d+))?$")
_MANUAL_ID_RE = re.compile(r"^m_(-?\d+)_(-?\d+)_(-?\d+)_(-?\d+)(?:_(\d+))?$")
_LEGACY_ID_RE = re.compile(r"^block_\d+$")


class LegacyRerunBlocked(RuntimeError):
    """Повторный OCR на листе старого формата с правками оператора."""


# ───────────────────────── формат листа ─────────────────────────

def header(graph: dict) -> dict:
    h = graph.get(HEADER_KEY)
    return h if isinstance(h, dict) else {}


def is_v3(graph: dict) -> bool:
    return header(graph).get("version") == FORMAT_VERSION


def format_of(graph: dict) -> str:
    """'v3' | 'legacy' | 'empty' (блоков нет — формат ещё не выбран)."""
    if is_v3(graph):
        return "v3"
    return "legacy" if (graph.get("text_blocks") or []) else "empty"


def current_run(graph: dict) -> int:
    try:
        return int(header(graph).get("ocr_run") or 0)
    except (TypeError, ValueError):
        return 0


# Источники блоков, которых сырой OCR не выдаёт: их пишет вкладка «Привязка
# подписей» (склейка — "merged", нарисованный/разрезанный блок — "unknown"),
# OCR-слой ручной правки ("manual") или чтение графа ("graph").
_EDITOR_SOURCES = ("merged", "unknown", "manual", "graph")


def _layer_sig(blocks) -> list:
    """Подпись слоя для сверки с сырым OCR: рамка и текст в порядке выдачи."""
    out = []
    for b in blocks or []:
        bbox = b.get("bbox") or []
        try:
            box = tuple(round(float(v), 2) for v in bbox)
        except (TypeError, ValueError):
            box = ()
        out.append((box, str(b.get("text") or "")))
    return out


def legacy_rerun_blocked(graph: dict, *, raw_blocks: list[dict] | None = None,
                         tab_saved: bool = False,
                         accept_differs: bool = False) -> str | None:
    """Причина запрета повторного OCR (по-русски, для оператора) или None.

    Запрет — только на листе старого формата и только при правках оператора.
    Старое слияние клало сырой OCR как есть (`block_1..N` по выдаче, источник
    OCR-ный), поэтому правкой считается ЛЮБОЙ след расхождения с ним:
      * привязки (до v3 их писал лишь оператор — авто-привязок в графе не было);
      * блоки, которых OCR не выдаёт (ручные, склейки, нарисованные во
        вкладке), и блоки, помеченные слитыми/удалёнными;
      * дыры и перестановки в нумерации `block_N` (удаление во вкладке);
      * `raw_blocks` (сырой OCR, из которого лист собран, `[{bbox, text}]`)
        — рамки/тексты расходятся с ним (исправленный текст);
      * сырого OCR нет, но вкладка лист сохраняла (`tab_saved`) — проверить
        нечем, сомнение в пользу оператора.
    Без правок повторный прогон законно переводит лист в v3: терять нечего.

    `accept_differs` — оператор подтвердил замену текста свежим OCR (ревью
    Fable R2-1): расхождение с сырым OCR при «чистой структуре» листа
    (`block_1..N`, OCR-ные источники, без привязок) не запрещает прогон.
    Такое расхождение бывает и без правок: до v3 `/ocr/start` переписывал
    ocr_result.json, а граф оставался от прошлого прогона. Прочие следы
    правок `accept_differs` не снимает.
    """
    if format_of(graph) != "legacy":
        return None
    blocks = graph.get("text_blocks") or []
    n_bind = len(graph.get("bindings") or [])
    n_manual = sum(1 for b in blocks if (b.get("source") or "") == "manual")
    n_tab = sum(1 for b in blocks
                if (b.get("source") or "") != "manual"
                and ((b.get("source") or "") in _EDITOR_SOURCES
                     or not b.get("source")
                     or b.get(EDITED_KEY)
                     or b.get("merged_into") is not None))
    renumbered = [b.get("id") for b in blocks] != [
        f"block_{i + 1}" for i in range(len(blocks))]
    differs = (raw_blocks is not None and not accept_differs
               and _layer_sig(blocks) != _layer_sig(raw_blocks))
    unverifiable = raw_blocks is None and tab_saved
    if not (n_bind or n_manual or n_tab or renumbered or differs
            or unverifiable):
        return None
    what = []
    if n_bind:
        what.append(f"привязок: {n_bind}")
    if n_manual:
        what.append(f"ручных блоков: {n_manual}")
    if n_tab:
        what.append(f"блоков, изменённых во вкладке: {n_tab}")
    if renumbered:
        what.append("блоки удалены или переставлены")
    if differs:
        what.append("лист расходится с прежним OCR")
    if unverifiable and not what:
        what.append("лист сохранялся во вкладке «Привязка подписей»")
    reason = ("Повторное распознавание недоступно: привязка подписей на этом "
              "листе сделана в старом формате (" + ", ".join(what) + "). "
              "Новый прогон OCR переставил бы блоки, и правки оператора "
              "уехали бы на чужие подписи или пропали бы.")
    if what == ["лист расходится с прежним OCR"]:
        reason += (" Если правок не было, распознайте заново с "
                   "подтверждением: текст листа будет заменён свежим OCR.")
    return reason


def legacy_rerun_forceable(graph: dict, *,
                           raw_blocks: list[dict] | None = None,
                           tab_saved: bool = False) -> bool:
    """Запрет снимается подтверждением оператора (`accept_differs`)."""
    return (legacy_rerun_blocked(graph, raw_blocks=raw_blocks,
                                 tab_saved=tab_saved) is not None
            and legacy_rerun_blocked(graph, raw_blocks=raw_blocks,
                                     tab_saved=tab_saved,
                                     accept_differs=True) is None)


# ───────────────────────── id блоков ─────────────────────────

def _round_box(bbox) -> tuple[int, int, int, int]:
    return tuple(int(round(float(v))) for v in bbox)  # type: ignore[return-value]


def _with_suffix(base: str, taken: set) -> str:
    if base not in taken:
        return base
    k = 2
    while f"{base}_{k}" in taken:
        k += 1
    return f"{base}_{k}"


def ocr_block_id(bbox, run: int, taken: set | None = None) -> str:
    x1, y1, x2, y2 = _round_box(bbox)
    return _with_suffix(f"r{int(run)}_{x1}_{y1}_{x2}_{y2}", taken or set())


def manual_block_id(bbox, taken: set | None = None) -> str:
    x1, y1, x2, y2 = _round_box(bbox)
    return _with_suffix(f"m_{x1}_{y1}_{x2}_{y2}", taken or set())


def is_ocr_id(block_id) -> bool:
    return bool(_OCR_ID_RE.match(str(block_id or "")))


def is_legacy_id(block_id) -> bool:
    return bool(_LEGACY_ID_RE.match(str(block_id or "")))


def sheet_place(block: dict):
    """Место блока на листе — из его id (v3 OCR). None у прочих блоков."""
    m = _OCR_ID_RE.match(str(block.get("id") or ""))
    if not m:
        return None
    return [float(m.group(i)) for i in (2, 3, 4, 5)]


def mark_edited(block: dict) -> dict:
    """Пометить блок правкой оператора (текст или рамка)."""
    block[EDITED_KEY] = True
    return block


def is_deleted(block: dict) -> bool:
    return bool(block.get("deleted"))


def tombstone(block: dict, by: str, run: int | None = None) -> dict:
    """Пометить блок удалённым на месте (не выбрасывать)."""
    block["merged_into"] = -1
    mark = {"by": by}
    if run is not None:
        mark["run"] = int(run)
    block["deleted"] = mark
    return block


def keeps_tombstone(block: dict) -> bool:
    """Удаление такого блока — надгробием, а не выбросом.

    Только блоки с OCR-id v3: их место повторный прогон найдёт снова. Ручной
    и старый (`block_N`) блок повторный прогон не сопоставляет — им надгробие
    ни к чему, они удаляются как раньше.
    """
    return is_ocr_id(block.get("id"))


# ───────────────────────── привязки ─────────────────────────

def make_binding(block_id: str, *, node_id=None, edge_key=None, text="",
                 origin: str = ORIGIN_OPERATOR, **extra) -> dict:
    """Запись привязки — ОДНА на обе двери (вкладка привязки и OCR-слой).

    Ключи и их порядок общие, иначе «одно и то же действие» давало бы два
    разных файла, а сверка двух дверей — ложные расхождения.
    """
    if origin not in ORIGINS:
        raise ValueError(f"origin привязки: {origin!r} (ожидалось {ORIGINS})")
    if node_id:
        b = {"block_id": block_id, "node_id": node_id, "kind": "node",
             "text": text or ""}
    elif edge_key:
        b = {"block_id": block_id, "edge_key": str(edge_key), "kind": "edge",
             "text": text or ""}
    else:
        raise ValueError("привязка без цели: нужен node_id или edge_key")
    b.update(extra)
    b["origin"] = origin
    return b


def binding_origin(binding: dict) -> str:
    """origin привязки; у старых записей без поля — operator.

    До v3 в граф привязки писал только оператор (обе двери — его жесты),
    поэтому прочитать отсутствие поля как «авто» значило бы разрешить
    повторному прогону их снять.
    """
    o = binding.get("origin")
    return o if o in ORIGINS else ORIGIN_OPERATOR


def is_operator_edited(block: dict) -> bool:
    """Блок правил оператор (`edited`: жест двери или расхождение со снимком)."""
    return bool(block.get(EDITED_KEY))


def edit_baseline(blocks: list[dict]) -> dict:
    """Снимок блоков редактора при загрузке: id -> {text, bbox, edited}.

    По нему `graph_text_layer` отличает правку ТЕКСТА оператором (правка,
    склейка) от нетронутого блока — страховка к пометке жестом (`edited`),
    если какая-то мутация редактора жест не пометила. Рамку здесь не
    сравниваем: её двигает и привязка (бокс садится к цели), а это не правка
    — блок навсегда выпал бы из обновлений OCR (red-team 07.12). Ручной сдвиг
    рамки помечают жесты дверей.
    """
    out = {}
    for b in blocks:
        bid = b.get("id")
        if not bid:
            continue
        out[bid] = {"text": b.get("text", "") or "",
                    "bbox": list(b.get("bbox") or []),
                    EDITED_KEY: bool(b.get(EDITED_KEY))}
    return out


def attention(graph: dict) -> list[dict]:
    """Что последний прогон оставил оператору на проверку."""
    att = header(graph).get("attention")
    return list(att) if isinstance(att, list) else []


def attention_message(graph: dict) -> str | None:
    """Текст для оператора (вкладка привязки) или None."""
    att = attention(graph)
    if not att:
        return None
    targets: dict = {}
    for b in graph.get("bindings") or []:
        if binding_origin(b) == ORIGIN_OPERATOR:
            tgt = b.get("node_id") or b.get("edge_key")
            if tgt:
                targets.setdefault(b.get("block_id"), []).append(str(tgt))
    lines = []
    for a in att:
        line = f"• «{a.get('text', '')}»"
        tg = targets.get(a.get("block_id"))
        if tg:
            line += " — привязана к " + ", ".join(tg)
        if a.get("absorbed"):
            line += ("; новый OCR прочёл здесь: "
                     + ", ".join(f"«{t}»" for t in a["absorbed"]))
        else:
            line += "; новый OCR здесь ничего не нашёл"
        lines.append(line)
    run = header(graph).get("ocr_run")
    return (f"Повторное распознавание (прогон {run}) не подтвердило "
            f"{len(att)} подпис(ь/и), которые вы правили или привязали. "
            "Они сохранены в том виде, как вы их оставили, и попадут в "
            "выгрузку; проверьте их:\n" + "\n".join(lines))


def clear_attention(graph: dict) -> bool:
    """Снять показанное оператору предупреждение. -> было ли что снимать."""
    h = graph.get(HEADER_KEY)
    if isinstance(h, dict) and "attention" in h:
        del h["attention"]
        return True
    return False


def live_bindings(graph: dict) -> list[dict]:
    """Привязки, чей блок не помечен удалённым (для потребителей текста)."""
    dead = {b.get("id") for b in graph.get("text_blocks") or []
            if is_deleted(b)}
    return [b for b in graph.get("bindings") or []
            if b.get("block_id") not in dead]


# ───────────────────────── повторный прогон ─────────────────────────

def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area = ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1])
            - inter)
    return inter / area if area > 0 else 0.0


def _cover(inner, outer) -> float:
    """Доля площади `inner`, лежащая внутри `outer`."""
    ix = max(0.0, min(inner[2], outer[2]) - max(inner[0], outer[0]))
    iy = max(0.0, min(inner[3], outer[3]) - max(inner[1], outer[1]))
    area = (inner[2] - inner[0]) * (inner[3] - inner[1])
    return (ix * iy) / area if area > 0 else 0.0


def _norm_text(t) -> str:
    return "".join(str(t or "").split()).upper()


def _content_key(blk: dict):
    """Порядок, не зависящий от порядка выдачи OCR (для суффиксов id)."""
    return (_round_box(blk["bbox"]), _norm_text(blk.get("text")),
            -float(blk.get("confidence") or 0), tuple(blk["bbox"]),
            str(blk.get("text") or ""))


def ocr_fingerprint(ocr_blocks: list[dict]) -> str:
    payload = json.dumps(sorted(json.dumps(
        [[float(v) for v in b["bbox"]], b.get("text") or "",
         float(b.get("confidence") or 0)], ensure_ascii=True)
        for b in ocr_blocks), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _fresh_block(src: dict, block_id: str) -> dict:
    return {
        "id": block_id,
        "bbox": [float(v) for v in src["bbox"]],
        "text": src.get("text", "") or "",
        "confidence": float(src.get("confidence", 0) or 0),
        "source": src.get("source") or "target",
        "merged_into": None,
    }


def merge_run(graph: dict, ocr_blocks: list[dict], *,
              raw_blocks: list[dict] | None = None,
              tab_saved: bool = False,
              accept_differs: bool = False) -> dict:
    """Влить блоки нового прогона OCR в граф. Мутирует `graph`, -> статистика.

    `ocr_blocks` — `[{bbox, text, confidence, source}]` в координатах листа.
    Лист старого формата с правками оператора -> `LegacyRerunBlocked`
    (`raw_blocks`/`tab_saved`/`accept_differs` — см. `legacy_rerun_blocked`).

    Правила v3:
      * новый блок, совпавший по месту со старым, получает СТАРЫЙ id —
        привязки на нём остаются на месте без всякого переноса;
      * у совпавшего блока, к которому есть привязка оператора, у склейки
        вкладки (`source = "merged"`) и у блока, правленого оператором
        (`edited`), не меняется ничего: и текст, и рамку уже выбрал оператор;
      * блок, удалённый оператором, остаётся удалённым; блок, удалённый
        прошлым прогоном, воскресает, если OCR снова его видит;
      * старый OCR-блок без пары — надгробие `deleted.by = "ocr"`, его
        авто-привязки снимаются; блок оператора (привязка оператора или
        склейка) без пары остаётся живым, как ручной: иначе KKS пропал бы
        из выгрузки, а склеенный текст — с листа;
      * блок, поправленный оператором (`edited`), защищён так же;
        новые блоки, почти целиком лежащие внутри блока оператора (куски
        разрезанной подписи), поглощаются, а неподтверждённые прогоном
        подписи оператора уходят в `header.attention` — вкладка показывает
        их оператору;
      * ручные блоки оператора прогон не трогает.
    """
    reason = legacy_rerun_blocked(graph, raw_blocks=raw_blocks,
                                  tab_saved=tab_saved,
                                  accept_differs=accept_differs)
    if reason:
        raise LegacyRerunBlocked(reason)

    fmt = format_of(graph)
    run = current_run(graph) + 1 if fmt == "v3" else 1
    new = [b for b in ocr_blocks if b.get("bbox") and len(b["bbox"]) == 4]
    new.sort(key=_content_key)

    if fmt != "v3":
        # Пустой лист или старый формат без правок: терять нечего.
        blocks = [_fresh_block(src, bid)
                  for src, bid in zip(new, assign_ocr_ids(new, run))]
        graph["text_blocks"] = blocks
        graph.setdefault("bindings", [])
        graph[HEADER_KEY] = {"version": FORMAT_VERSION, "ocr_run": run,
                             "ocr_sha": ocr_fingerprint(new)}
        return {"run": run, "kept": 0, "added": len(blocks), "deleted": 0,
                "resurrected": 0, "orphaned_operator": 0,
                "dropped_auto": 0, "migrated_from": fmt}

    old = list(graph.get("text_blocks") or [])
    bindings = list(graph.get("bindings") or [])
    operator_bound = {b.get("block_id") for b in bindings
                      if binding_origin(b) == ORIGIN_OPERATOR}
    # Блок, который оператор выбрал (привязал) или поправил (текст, рамка,
    # слияние — пометка `edited`, ревью Fable R2-2 и починка п. 23; склейка вкладки — ещё и `source =
    # "merged"`, ревью Fable R2), — его. Прогон не перезаписывает его и не
    # хоронит. Только блоки прогонов OCR (место из id): ручные блоки прогон
    # не сопоставляет вовсе и не трогает и так.
    protected = {b.get("id") for b in old if sheet_place(b) is not None
                 and (b.get("id") in operator_bound or is_operator_edited(b)
                      or (b.get("source") or "") == "merged")}

    cands = [(i, sheet_place(b)) for i, b in enumerate(old)]
    cands = [(i, p) for i, p in cands if p is not None]
    pairs = []
    for j, src in enumerate(new):
        nb = [float(v) for v in src["bbox"]]
        nt = _norm_text(src.get("text"))
        for i, place in cands:
            iou = _iou(nb, place)
            if iou >= MATCH_IOU:
                same = nt == _norm_text(old[i].get("text"))
                # Совпавший текст — первым: две рамки, совпавшие после
                # округления, иначе разошлись бы по порядку списка.
                pairs.append((-int(same), -iou, i, j))
    pairs.sort()
    match_old: dict[int, int] = {}
    used_new: set = set()
    for _s, _iou_neg, i, j in pairs:
        if i in match_old or j in used_new:
            continue
        match_old[i] = j
        used_new.add(j)

    stats = {"run": run, "kept": 0, "added": 0, "deleted": 0,
             "resurrected": 0, "orphaned_operator": 0, "dropped_auto": 0,
             "operator_kept": 0, "absorbed": 0, "migrated_from": None}

    # Куски подписи оператора. Прогон мог разрезать её («10LAB20 AA101» ->
    # «10LAB20» + «AA101», у каждого куска IoU < порога) или прочесть иначе.
    # Новый блок, почти целиком лежащий внутри живого блока оператора, —
    # его кусок: в лист он не идёт (дубль поверх выбора оператора), а его
    # текст уходит оператору на проверку.
    absorbed_by: dict[int, list[str]] = {}
    for i, blk in enumerate(old):
        deleted = blk.get("deleted") or {}
        if (blk.get("id") not in protected
                or deleted.get("by") == DELETED_BY_OPERATOR):
            continue
        # Место из id — всегда; текущая рамка — только если её выбрал
        # оператор (правка/склейка). Рамку привязанного блока двигает к цели
        # сама привязка, и под ней может оказаться чужая новая подпись —
        # её глотать нельзя (red-team 07.12).
        own_frame = (is_operator_edited(blk)
                     or (blk.get("source") or "") == "merged")
        rects = [r for r in (sheet_place(blk),
                             blk.get("bbox") if own_frame else None)
                 if r and len(r) == 4]
        for j, src in enumerate(new):
            if j in used_new:
                continue
            nb = [float(v) for v in src["bbox"]]
            if max((_cover(nb, [float(v) for v in r]) for r in rects),
                   default=0.0) >= ABSORB_COVER:
                used_new.add(j)
                absorbed_by.setdefault(i, []).append(
                    (nb[0], src.get("text", "") or ""))
                stats["absorbed"] += 1

    out = []
    notes: list[dict] = []
    for i, blk in enumerate(old):
        blk = dict(blk)
        deleted = blk.get("deleted") or {}
        if (blk.get("id") in protected
                and deleted.get("by") != DELETED_BY_OPERATOR):
            # Выбор/правка оператора: текст и рамку не трогаем, и блок не
            # хороним, даже если прогон его не подтвердил (не нашёл пару по
            # месту): иначе привязка осиротеет и KKS молча уйдёт из FXML.
            # Надгробие прошлого прогона снимаем.
            if deleted:
                stats["resurrected"] += 1
                blk.pop("deleted", None)
                blk["merged_into"] = None
            elif i in match_old:
                stats["kept"] += 1
            pieces = [t for _x, t in sorted(absorbed_by.get(i, []))]
            # Прогон прочёл ровно выбор оператора (склейку целиком или его
            # куски подряд) — подтверждение, а не повод для тревоги.
            confirmed = bool(pieces) and _norm_text("".join(pieces)) == \
                _norm_text(blk.get("text"))
            if i not in match_old:
                stats["operator_kept"] += 1
            if (i not in match_old or pieces) and not confirmed:
                # Не подтверждён — или подтверждён, но внутри блока прогон
                # прочёл ещё что-то: что именно, оператор должен видеть.
                notes.append({"block_id": blk.get("id"),
                              "text": blk.get("text", "") or "",
                              "reason": (ATTN_NOT_CONFIRMED
                                         if i not in match_old
                                         else ATTN_ABSORBED),
                              "absorbed": sorted(pieces)})
        elif i in match_old:
            src = new[match_old[i]]
            if deleted.get("by") == DELETED_BY_OPERATOR:
                pass                                   # удалён оператором
            else:
                if deleted:
                    stats["resurrected"] += 1
                else:
                    stats["kept"] += 1
                blk.pop("deleted", None)
                blk.update({
                    "bbox": [float(v) for v in src["bbox"]],
                    "text": src.get("text", "") or "",
                    "confidence": float(src.get("confidence", 0) or 0),
                    "merged_into": None,
                })
        elif sheet_place(blk) is not None and not is_deleted(blk):
            tombstone(blk, DELETED_BY_OCR, run)
            stats["deleted"] += 1
        out.append(blk)

    fresh = [src for j, src in enumerate(new) if j not in used_new]
    for src, bid in zip(fresh, assign_ocr_ids(
            fresh, run, {b.get("id") for b in out})):
        out.append(_fresh_block(src, bid))
        stats["added"] += 1

    dead = {b.get("id") for b in out if is_deleted(b)}
    kept_bindings = []
    for b in bindings:
        if b.get("block_id") in dead:
            if binding_origin(b) == ORIGIN_AUTO:
                stats["dropped_auto"] += 1
                continue
            stats["orphaned_operator"] += 1
        kept_bindings.append(b)
    if stats["orphaned_operator"]:
        # После починки сюда приходят только привязки оператора на блоках,
        # удалённых самим оператором (его же решение), — не «потеря».
        logger.warning(
            "OCR прогон %d: %d привязок оператора на блоках, удалённых "
            "оператором; привязки сохранены в файле", run,
            stats["orphaned_operator"])
    if notes:
        logger.warning(
            "OCR прогон %d не подтвердил %d подписей оператора — сохранены "
            "как были, оператору показано предупреждение: %s", run,
            len(notes), [n["text"] for n in notes])

    graph["text_blocks"] = out
    graph["bindings"] = kept_bindings
    graph[HEADER_KEY] = {"version": FORMAT_VERSION, "ocr_run": run,
                         "ocr_sha": ocr_fingerprint(new)}
    if notes:
        graph[HEADER_KEY]["attention"] = notes
    return stats


# ───────────────────── вкладка «Привязка подписей» ─────────────────────
#
# Редактор вкладки живёт индексами (`ocr_block_idx`), граф — id. Перевод в
# обе стороны — здесь, рядом с правилами id: раньше он был размазан по
# `_load_data`/`_save_binding` и при каждом сохранении перенумеровывал блоки
# в `block_{i+1}` — это и есть «привязки молча уезжают».

def assign_ocr_ids(blocks: list[dict], run: int, taken: set | None = None
                   ) -> list[str]:
    """id прогона `run` для блоков, в ПОРЯДКЕ ВХОДА (индексы не трогаются).

    Суффиксы совпавших рамок раздаются по содержимому, а не по порядку
    выдачи OCR — тот же порядок, что у `merge_run`.
    """
    taken = set(taken or ())
    order = sorted(range(len(blocks)), key=lambda i: _content_key(blocks[i]))
    ids: list = [None] * len(blocks)
    for i in order:
        ids[i] = ocr_block_id(blocks[i]["bbox"], run, taken)
        taken.add(ids[i])
    return ids


def editor_view(graph: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """Граф -> (блоки редактора, привязки редактора, отложенные привязки).

    Блоки несут свой `id` — сохранение вернёт его как есть. Надгробия едут в
    редактор удалёнными (`merged_into = -1`: редактор их не рисует), чтобы
    сохранение не потеряло их. Привязки на надгробиях в редактор НЕ идут
    (узел выглядел бы привязанным к невидимой подписи) — они откладываются и
    возвращаются в граф при сохранении без изменений.
    """
    blocks: list[dict] = []
    id_to_idx: dict = {}
    for i, tb in enumerate(graph.get("text_blocks") or []):
        id_to_idx[tb.get("id")] = i
        blk = {
            "id": tb.get("id"),
            "bbox": tb.get("bbox"),
            "text": tb.get("text", ""),
            "confidence": tb.get("confidence", 0),
            "source": tb.get("source", "graph"),
        }
        if tb.get(EDITED_KEY):
            blk[EDITED_KEY] = True
        if is_deleted(tb):
            blk["merged_into"] = -1
            blk["deleted"] = dict(tb.get("deleted") or {})
        blocks.append(blk)
    bindings: list[dict] = []
    deferred: list[dict] = []
    for gb in graph.get("bindings") or []:
        idx = id_to_idx.get(gb.get("block_id"))
        if idx is None:
            continue
        if blocks[idx].get("merged_into") is not None:
            deferred.append(dict(gb))
            continue
        nb = {"ocr_block_idx": idx, "text": gb.get("text", ""),
              "bbox": blocks[idx]["bbox"], "origin": binding_origin(gb)}
        if gb.get("node_id"):
            nb["node_id"] = gb["node_id"]
        elif gb.get("edge_key"):
            nb["edge_key"] = gb["edge_key"]
        else:
            continue
        bindings.append(nb)
    return blocks, bindings, deferred


def graph_text_layer(blocks: list[dict], bindings: list[dict], *,
                     deferred: list[dict] | None = None,
                     legacy: bool = False,
                     baseline: dict | None = None):
    """Редактор -> (text_blocks, bindings графа, active_blocks, idx_map).

    * Активный блок (не удалён и с текстом) сохраняет свой id; блок без id
      (нарисован/разрезан оператором) получает ручной id по месту. Режим
      `legacy` (лист без заголовка v3 и без id у блоков) — прежняя
      нумерация `block_{i+1}`: такой лист повторный OCR не переживёт
      всё равно (`legacy_rerun_blocked`), а id старых привязок сохранятся.
    * Удалённый блок прогона OCR — надгробие (`deleted.by = operator`, если
      метки ещё нет); прочие удалённые и пустые блоки выбрасываются, как и
      раньше.
    * Привязка — `make_binding` (одна запись на обе двери); `origin`
      сохраняется, у новой привязки — operator.
    * Правка оператора: блок, помеченный жестом двери (`edited`, ревью
      Fable R2-2), или чей текст/рамка разошлись со снимком `baseline`
      (`edit_baseline` при загрузке — страховка для склейки и любой мутации
      редактора без жеста), уходит в граф с `edited: true` — повторный
      прогон OCR его не перезапишет.
    """
    active: list[dict] = []
    text_blocks: list[dict] = []
    tomb: list[dict] = []
    idx_map: dict = {}
    taken = {b.get("id") for b in blocks if b.get("id")}
    for i, block in enumerate(blocks):
        bid = block.get("id")
        alive = (block.get("merged_into") is None
                 and (block.get("text") or "").strip())
        if not alive:
            if bid and keeps_tombstone(block):
                t = {"id": bid, "bbox": block.get("bbox"),
                     "text": block.get("text", ""),
                     "confidence": block.get("confidence", 0),
                     "source": block.get("source", "unknown"),
                     "merged_into": -1}
                if block.get("deleted"):
                    t["deleted"] = dict(block["deleted"])
                else:
                    tombstone(t, DELETED_BY_OPERATOR)
                tomb.append(t)
            continue
        if legacy and not bid and f"block_{len(active) + 1}" not in taken:
            bid = f"block_{len(active) + 1}"
            taken.add(bid)
        elif not bid:
            bid = manual_block_id(block.get("bbox") or [0, 0, 0, 0], taken)
            taken.add(bid)
        idx_map[i] = len(active)
        base = (baseline or {}).get(bid) if bid else None
        edited = (is_operator_edited(block)
                  or bool(base and base.get(EDITED_KEY))
                  or bool(base and (block.get("text") or "") != base["text"]))
        active.append({
            "id": bid,
            "bbox": block.get("bbox"),
            "text": block.get("text", ""),
            "confidence": block.get("confidence", 0),
            "source": block.get("source", "unknown"),
            "origin": block.get("origin", "unknown"),
        })
        tblk = {
            "id": bid,
            "bbox": block.get("bbox"),
            "text": block.get("text", ""),
            "confidence": block.get("confidence", 0),
            "source": block.get("source", "unknown"),
            "merged_into": None,
        }
        if edited:
            # Ключ — только у правленых: граф листа без правок не меняется.
            active[-1][EDITED_KEY] = True
            tblk[EDITED_KEY] = True
        text_blocks.append(tblk)
    out_bindings: list[dict] = []
    for b in bindings:
        old_idx = b.get("ocr_block_idx")
        if old_idx is None or old_idx not in idx_map:
            continue
        a = active[idx_map[old_idx]]
        origin = b.get("origin") if b.get("origin") in ORIGINS \
            else ORIGIN_OPERATOR
        if b.get("node_id"):
            out_bindings.append(make_binding(
                a["id"], node_id=b["node_id"], text=a["text"], origin=origin))
        elif b.get("edge_key"):
            out_bindings.append(make_binding(
                a["id"], edge_key=b["edge_key"], text=a["text"],
                origin=origin))
    tomb_ids = {t["id"] for t in tomb}
    for d in deferred or []:
        if d.get("block_id") in tomb_ids:
            out_bindings.append(dict(d))
    return text_blocks + tomb, out_bindings, active, idx_map
