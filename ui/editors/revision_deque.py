"""Стек отмены, который считает свои изменения (пункт 48).

Вкладки «Трубы» / «Перекрёстки» судили о несохранённых правках по ДЛИНЕ
стека: `len(undo_stack) > baseline`. Длина — плохой счётчик:

* Ctrl+Z после сохранения укорачивает стек — правка есть, а «изменений нет»;
* стек ограничен (`maxlen`): на полном стеке новое действие длину не меняет;
* впёк полилиний пересобирает стек и меняет длину без действия оператора.

`RevisionDeque.revision` растёт на КАЖДОЙ записи в стек и на каждом снятии
с него — то есть на любом действии и на любой отмене. Вкладка запоминает
ревизию на сохранении и сравнивает с ней: «то, что на экране, == то, что
на сервере» только при той же ревизии.
"""

from __future__ import annotations

from collections import deque


class RevisionDeque(deque):
    """`deque` с монотонным счётчиком изменений `revision`."""

    def __init__(self, iterable=(), maxlen=None, revision: int = 0):
        super().__init__(iterable, maxlen)
        self.revision = int(revision)

    def append(self, item):
        super().append(item)
        self.revision += 1

    def appendleft(self, item):
        super().appendleft(item)
        self.revision += 1

    def extend(self, items):
        super().extend(items)
        self.revision += 1

    def pop(self):
        item = super().pop()
        self.revision += 1
        return item

    def popleft(self):
        item = super().popleft()
        self.revision += 1
        return item

    def remove(self, value):
        super().remove(value)
        self.revision += 1

    def clear(self):
        super().clear()
        self.revision += 1

    def touch(self) -> None:
        """Изменение без новой записи в стеке (продолжение мазка ластика):
        ревизия растёт, чтобы сохранённое посреди мазка не считалось
        сохранённым целиком (проверка починки 07.12)."""
        self.revision += 1

    def rebuilt(self, items) -> "RevisionDeque":
        """Новый стек того же размера с ``items`` и продолженной ревизией."""
        return RevisionDeque(items, maxlen=self.maxlen, revision=self.revision + 1)
