"""
ocr_fixes.py — лечение OCR кодом (п. 20 плана работ), боевой путь pipeline_clean.

Всё здесь включается ТОЛЬКО флагом проекта `ocr.code_fixes: true` (по умолчанию
выкл). Выкл — pipeline_clean не зовёт ни одной функции модуля, выход побайтно
прежний (тест `tests/test_ocr_code_fixes.py::test_flag_off_*`).

Три лечения:
  1) normalize_homoglyphs(text) — греческие/латинские/кириллические ДВОЙНИКИ
     (Surya на тегах путает Α/A/А, Τ/T/Т, Ρ/P/Р ...) приводятся к алфавиту, который
     в слове преобладает. Зовётся ДО junk_reason: иначе тег целиком из греческих
     двойников («ΤΚ-101») уходит в мусор как foreign_script.
  2) MAX_TOKENS — потолок длины ответа Surya на кусок строки (зацикливание VLM на
     кривом кропе давало сотни токенов и минуты на лист).
  3) rotated_pass_boxes(...) — второй проход YOLO-text по листу, повёрнутому на 90°
     по часовой: вертикальный текст (читается снизу вверх) становится горизонтальным,
     детектор, обученный на горизонтали, его находит. Отсев: берём только рамки,
     вертикальные в координатах листа (их recognize_boxes сам повернёт вправо), и
     только те, что не перекрыты рамками первого прохода.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# --- 1) двойники -----------------------------------------------------------------

# Латиница <-> кириллица: начертания, которые на чертеже не различить.
_LAT2CYR = {
    "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К", "M": "М",
    "O": "О", "P": "Р", "T": "Т", "X": "Х", "Y": "У",
    "a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у",
}
_CYR2LAT = {v: k for k, v in _LAT2CYR.items()}

# Греческие двойники. Φ/φ НЕ трогаем: Φ — знак диаметра (ALLOWED в text_filter).
_GRK2LAT = {
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "α": "a", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t",
    "υ": "u", "χ": "x",
}
_GRK2CYR = {
    "Α": "А", "Β": "В", "Γ": "Г", "Ε": "Е", "Η": "Н", "Κ": "К", "Λ": "Л",
    "Μ": "М", "Ο": "О", "Π": "П", "Ρ": "Р", "Τ": "Т", "Υ": "У", "Χ": "Х",
    "α": "а", "κ": "к", "ο": "о", "π": "п", "ρ": "р", "τ": "т", "χ": "х",
}


def _script(c: str) -> str | None:
    o = ord(c)
    if ("A" <= c <= "Z") or ("a" <= c <= "z"):
        return "lat"
    if 0x0400 <= o <= 0x04FF:
        return "cyr"
    if 0x0370 <= o <= 0x03FF:
        return "grk"
    return None


def _target(word: str) -> str | None:
    """Алфавит слова: 'lat' | 'cyr' | None (не решить — лат./кир. не трогаем).

    Решают сначала НЕДВУСМЫСЛЕННЫЕ буквы (у которых нет двойника: L, N, Д, П ...),
    при равенстве — все латинские против всех кириллических.
    """
    lat_u = cyr_u = lat_a = cyr_a = 0
    for c in word:
        s = _script(c)
        if s == "lat":
            lat_a += 1
            if c not in _LAT2CYR:
                lat_u += 1
        elif s == "cyr":
            cyr_a += 1
            if c not in _CYR2LAT:
                cyr_u += 1
    if lat_u != cyr_u:
        return "lat" if lat_u > cyr_u else "cyr"
    if lat_a != cyr_a:
        return "lat" if lat_a > cyr_a else "cyr"
    return None


def _normalize_word(word: str) -> str:
    """До неподвижной точки. Один шаг может сам сдвинуть перевес: греческий
    двойник в слове без перевеса уходит в латиницу (Ν->N — уже недвусмысленная
    буква), и тогда второй шаг перевёл бы кириллические двойники. Без этого
    normalize(normalize(s)) != normalize(s) (red-team п. 20). Сходится за ≤2 шага:
    после первого греческих двойников нет, а перевод в алфавит перевеса его
    только усиливает; третий — страховка."""
    for _ in range(3):
        nxt = _normalize_once(word)
        if nxt == word:
            return word
        word = nxt
    return word


def _pieces(word: str) -> list[str]:
    """Куски слова между разделителями (-, /, ., скобки ... — всё, что не буква и
    не цифра). Разделители — отдельными элементами. Цифры НЕ режут: в KKS
    «10LАB20АА001» буквы по обе стороны цифр — один код."""
    out, cur = [], ""
    for c in word:
        if c.isalnum():
            cur += c
        else:
            if cur:
                out.append(cur)
                cur = ""
            out.append(c)
    if cur:
        out.append(cur)
    return out


def _locked(piece: str) -> bool:
    """Кусок из ≥2 букв одного алфавита (лат. или кир.) без греческих: он сам по
    себе написан связно — перевес других кусков строки его не переписывает
    («НАСОС/PUMP», «РУ-10kV», ревью R1). Одиночная буква («T1-ПД») свидетельством
    не считается и идёт за перевесом слова."""
    scripts = [_script(c) for c in piece if _script(c)]
    return len(scripts) >= 2 and len(set(scripts)) == 1 and scripts[0] != "grk"


def _map_piece(piece: str, tgt: str | None) -> str:
    out = []
    for c in piece:
        s = _script(c)
        if s == "grk":
            # Слово без латиницы и кириллицы (одни греческие) — по умолчанию в
            # латиницу: KKS-профиль боевой, кириллический профиль сам переводит
            # лат.->кир. в своих поправках (CONFIG_REFERENCE §4.3).
            table = _GRK2CYR if tgt == "cyr" else _GRK2LAT
            out.append(table.get(c, c))
        elif s == "lat" and tgt == "cyr":
            out.append(_LAT2CYR.get(c, c))
        elif s == "cyr" and tgt == "lat":
            out.append(_CYR2LAT.get(c, c))
        else:
            out.append(c)
    return "".join(out)


def _normalize_once(word: str) -> str:
    """Перевес — по кускам между разделителями: связный кусок одного алфавита не
    трогаем; смешанный кусок решает свой перевес, а при ничьей (или если в нём
    одни греческие/одиночная буква) — перевес всего слова."""
    if not any(_script(c) for c in word):
        return word
    word_tgt = _target(word)
    out = []
    for piece in _pieces(word):
        if not any(_script(c) for c in piece) or _locked(piece):
            out.append(piece)
            continue
        scripts = {_script(c) for c in piece} - {None, "grk"}
        tgt = _target(piece) if len(scripts) > 1 else None
        out.append(_map_piece(piece, tgt or word_tgt))
    return "".join(out)


def normalize_homoglyphs(text: str) -> str:
    """Двойники Α/A/А ... -> алфавит, преобладающий в слове (слово = до пробела;
    внутри слова — по кускам между разделителями, см. _normalize_once).

    Цифры не трогаем (0/О, 3/З — слишком рискованно). Пробелы сохраняются как есть.
    """
    if not text:
        return text
    return " ".join(_normalize_word(w) for w in text.split(" "))


# --- 2) потолок токенов ------------------------------------------------------------

MAX_TOKENS = 64


# --- 3) второй проход по повёрнутому листу ----------------------------------------

VERTICAL_RATIO = 1.4      # тот же порог, что в recognize_surya._crop_oriented
ROTATED_IOA_DROP = 0.3    # рамка второго прохода, перекрытая первым на ≥30%, — дубль


def unrotate_box(box, H: int):
    """Рамка из листа, повёрнутого на 90° по часовой (cv2.ROTATE_90_CLOCKWISE),
    -> в координаты исходного листа высотой H. Точка (u, v) листа переходит в
    (H - v, u) повёрнутого, обратно: x = y', y = H - x'."""
    x0r, y0r, x1r, y1r = (float(v) for v in box[:4])
    return [y0r, H - x1r, y1r, H - x0r]


def _ioa_small(a, b) -> float:
    """Доля площади a, покрытая b."""
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    aa = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    return ix * iy / aa


def filter_rotated(rot_boxes, base_boxes, H: int):
    """Отсев второго прохода. rot_boxes — в координатах повёрнутого листа.

    Возврат: (оставленные рамки в координатах листа, счётчики причин отсева).
    """
    kept = []
    n_not_vertical = n_covered = 0
    for rb in rot_boxes:
        b = unrotate_box(rb, H)
        w, h = b[2] - b[0], b[3] - b[1]
        if w <= 0 or h <= VERTICAL_RATIO * w:
            n_not_vertical += 1       # горизонталь/квадрат — дело первого прохода
            continue
        if any(_ioa_small(b, a) >= ROTATED_IOA_DROP for a in base_boxes) or \
           any(_ioa_small(b, a) >= ROTATED_IOA_DROP for a in kept):
            n_covered += 1
            continue
        kept.append(b)
    return kept, {"not_vertical": n_not_vertical, "covered": n_covered}


def rotated_pass_boxes(model, bgr, base_boxes, *, predict_tiled, merge_overlap,
                       tile, overlap, conf, device, merge: bool):
    """Второй проход YOLO-text по повёрнутому листу -> добавочные вертикальные рамки.

    predict_tiled/merge_overlap передаются вызывающим (pipeline_clean), чтобы тесты
    подменяли их там же, где и для первого прохода.
    """
    import cv2

    H = bgr.shape[0]
    rot = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    rboxes = predict_tiled(model, rot, tile, overlap, conf, device)
    n_raw = len(rboxes)
    if merge:
        rboxes = merge_overlap(rboxes)   # схлопывание — в повёрнутых координатах,
        #                                  где эти строки горизонтальны
    kept, why = filter_rotated(rboxes, base_boxes, H)
    logger.info("OCR rotated pass: raw=%d merged=%d kept=%d dropped not_vertical=%d covered=%d",
                n_raw, len(rboxes), len(kept), why["not_vertical"], why["covered"])
    return kept, {"raw": n_raw, "kept": len(kept), **why}
