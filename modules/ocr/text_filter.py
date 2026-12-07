"""
text_filter.py — пост-обработка распознанных боксов (домен-универсально).

Порт pid_detect/pid_filter.py:
  junk_reason(text, conf) -> причина дропа или None (мусор/символы/чужой алфавит/повтор)
  dedup(items)            -> убирает вложенные/дублирующиеся боксы

Без проектных констант: набор символов тега + геометрия (доли). conf — опционально.
Согласуется с классикой post-OCR (доля не-букв, чужой алфавит, вырожденный повтор,
опц. порог уверенности) и доменной спецификой P&ID (символы тегов ISA/KKS: Ø, №, /, -).
"""
from __future__ import annotations

import logging
import re

import numpy as np

logger = logging.getLogger(__name__)

_CYR = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯабвгдеёжзийклмнопрстуфхцчшщъыьэюя"
_LAT = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_DIG = "0123456789"
ALNUM = set(_CYR + _LAT + _DIG)
ALLOWED = ALNUM | set("-/.,:№Ø∅ØøΦ()°%+ ")   # допустимые в тегах символы


def _alnum(t):
    return [c for c in t if c in ALNUM]


def junk_reason(text, conf=1.0, min_alnum_ratio=0.34, max_foreign_ratio=0.34,
                conf_short=0.0):
    """Возвращает причину, по которой бокс — мусор, или None если это валидный текст."""
    t = (text or "").strip()
    if not t:
        return "empty"
    ns = t.replace(" ", "")
    if not ns:
        return "empty"
    al = _alnum(ns)
    # 1) почти одни символы/пунктуация (но Ø25, №8 проходят — там есть цифры)
    if len(al) / len(ns) < min_alnum_ratio:
        return "mostly_symbols"
    # 2) чужой алфавит (деванагари/CJK/матзнаки от кривой вертикали)
    foreign = [c for c in ns if c not in ALLOWED]
    if len(foreign) / len(ns) > max_foreign_ratio:
        return "foreign_script"
    # 3) вырожденный повтор одного символа
    if len(al) >= 4 and len(set(al)) == 1:
        return "repeat_char"
    # 4) низкая уверенность + короткий (опционально, по умолчанию выкл)
    if conf_short > 0 and conf < conf_short and len(al) <= 2:
        return "low_conf_short"
    return None


def _iou_ioa(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    aa = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    ab = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    iou = inter / (aa + ab - inter)
    ioa = inter / min(aa, ab)        # доля меньшего внутри пересечения
    return iou, ioa


def _norm(s):
    return re.sub(r"\s+", "", (s or "").lower())


def _overlap_candidates(bboxes, pos, order):
    """Позиции jj > pos (в порядке order), чьи рамки пересекаются с рамкой order[pos]
    положительной площадью по обеим осям. Пары вне списка имеют inter == 0 (п. 45)."""
    i = order[pos]
    rest = order[pos + 1:]
    b = bboxes[rest]
    a = bboxes[i]
    ok = ((np.minimum(a[2], b[:, 2]) > np.maximum(a[0], b[:, 0]))
          & (np.minimum(a[3], b[:, 3]) > np.maximum(a[1], b[:, 1])))
    return (np.nonzero(ok)[0] + pos + 1).tolist()


def dedup(items, iou_thr=0.5, ioa_thr=0.6):
    """items: [{bbox,text,conf,...}]. Помечает дубли. Возврат: (kept, dropped[(item,reason)]).

    Ускорение (п. 45 плана работ): пары с непересекающимися рамками пропускаются —
    при inter == 0 iou = ioa = 0 и ни одно условие сброса не срабатывает (если пороги
    > 0); нормализация текста — один раз на бокс. Результат и порядок — те же.
    """
    n = len(items)
    drop = [False] * n
    order = sorted(range(n), key=lambda i: -(items[i].get("conf", 0)))  # сильные первыми
    norms = [None] * n
    fast = n > 1 and iou_thr > 0 and ioa_thr > 0
    if fast:
        try:
            bboxes = np.asarray([items[i]["bbox"][:4] for i in range(n)], dtype=np.float64)
            order_arr = np.asarray(order, dtype=np.intp)
        except (TypeError, ValueError):
            logger.debug("dedup: bbox не приводятся к массиву, полный перебор пар",
                         exc_info=True)
            fast = False
        else:
            if bboxes.ndim != 2 or bboxes.shape[1] != 4:
                fast = False
    for ii in range(n):
        i = order[ii]
        if drop[i]:
            continue
        a = items[i]["bbox"]
        cand = _overlap_candidates(bboxes, ii, order_arr) if fast else range(ii + 1, n)
        for jj in cand:
            j = order[jj]
            if drop[j]:
                continue
            b = items[j]["bbox"]
            iou, ioa = _iou_ioa(a, b)
            if norms[i] is None:
                norms[i] = _norm(items[i].get("text"))
            if norms[j] is None:
                norms[j] = _norm(items[j].get("text"))
            ti, tj = norms[i], norms[j]
            text_dup = ti and tj and (ti == tj or ti in tj or tj in ti)
            if ioa >= ioa_thr or iou >= iou_thr or (text_dup and ioa > 0.2):
                drop[j] = True            # i сильнее -> j дубль
    kept = [items[i] for i in range(n) if not drop[i]]
    dropped = [(items[i], "duplicate") for i in range(n) if drop[i]]
    return kept, dropped
