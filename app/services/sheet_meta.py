"""
Метаданные листа при загрузке (Ф1-Д.4, В9, В10): станция, тип листа, тип обозначений.

Пишутся в колонки миграции 0014 (`app/models/diagram.py`): все NULL, без
перечислений в БД — значения строкой.

Список станций (В10, фаза 1) — плоский текстовый файл вне git: путь в
`settings.STATIONS_FILE`; пусто (по умолчанию) — `stations.txt` в папке
данных сервера, родителе `STORAGE_PATH` (в контейнерах `/storage/stations.txt`,
локально `./storage/stations.txt`; В10 — там же потом профили станций). Шаблон — `configs/stations.example.txt` (в git), реальный файл —
в `.gitignore`. Одна станция на строку, `#` — комментарий, пустые строки и
повторы пропускаются. Файл перечитывается при каждом запросе (он маленький):
правка списка не требует перезапуска сервера.

NULL станции = «станция неизвестна» (старый клиент или «Универсальная»):
не отказ, лист грузится как раньше.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from app.core.logging import get_logger

logger = get_logger(__name__)

# Длины — по колонкам 0014 (`String(100)` / `String(32)`).
STATION_MAX_LEN = 100

# Тип листа и тип обозначений — строкой (В9); код → подпись для клиента.
SHEET_TYPES = {
    "scan": "Скан",
    "raster": "Растр",
    "vector": "Вектор",
}
DESIGNATION_TYPES = {
    "kks": "KKS",
    "station_tags": "Станционные теги",
    "isa": "ISA",
}


class SheetMetaError(ValueError):
    """Значение метаданных листа вне допустимого списка (→ 400)."""


def stations_file_path(stations_file: str, storage_path: str) -> Path:
    """Путь списка станций: явный `STATIONS_FILE` или папка данных сервера
    (родитель `STORAGE_PATH`, рядом с `diagrams/`) — В10."""
    if stations_file and stations_file.strip():
        return Path(stations_file.strip())
    return Path(storage_path).parent / "stations.txt"


def load_stations(path: Path | str) -> list[str]:
    """Станции из плоского файла; файла нет — пустой список (не ошибка).

    Нечитаемый файл (права, кодировка) — тоже пустой список, но с ошибкой в
    логе: загрузка листов не должна вставать из-за списка станций.
    """
    path = Path(path)
    if not path.is_file():
        logger.info("список станций %s не найден — станций нет", path)
        return []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("список станций %s не читается: %s — станций нет", path, exc)
        return []
    out: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        if len(name) > STATION_MAX_LEN:
            logger.warning("список станций %s:%d: имя длиннее %d символов — пропущено",
                           path, lineno, STATION_MAX_LEN)
            continue
        if name not in out:
            out.append(name)
    return out


def _blank(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


def resolve_station(value: Optional[str], stations: list[str]) -> Optional[str]:
    """Станция из формы загрузки → значение колонки.

    Пусто/нет поля (старый клиент) → None («станция неизвестна»). Имя не из
    списка → `SheetMetaError`: в БД не должны попадать опечатки, иначе
    выборка «проверенные листы станции X» их не найдёт.
    """
    value = _blank(value)
    if value is None:
        return None
    if value not in stations:
        raise SheetMetaError(f"Станции {value!r} нет в списке станций сервера")
    return value


def resolve_code(value: Optional[str], allowed: dict, what: str) -> Optional[str]:
    """Тип листа / тип обозначений: пусто → None, код не из списка → ошибка."""
    value = _blank(value)
    if value is None:
        return None
    if value not in allowed:
        raise SheetMetaError(
            f"Неизвестный {what} {value!r}; допустимо: {sorted(allowed)}")
    return value
